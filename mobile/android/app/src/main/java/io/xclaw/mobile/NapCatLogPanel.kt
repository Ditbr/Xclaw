package io.xclaw.mobile

import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.isVisible
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import io.xclaw.mobile.databinding.ActivityNapcatBinding
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

internal class NapCatLogPanel(
    private val activity: AppCompatActivity,
    private val binding: ActivityNapcatBinding,
    private val currentCredential: () -> String?,
    private val reauthenticate: suspend (String) -> Unit,
    private val listFiles: suspend () -> List<String>,
    private val readFile: suspend (String) -> String,
    private val authenticationError: (Exception) -> Boolean,
) {
    private val liveLines = ArrayDeque<String>()
    private var stream: Any? = null // Guarded by liveLines because Go invokes callbacks on background threads.
    private var scope: CoroutineScope? = null
    private var transport: NapCatTransport? = null
    private var liveJob: Job? = null
    private var historyJob: Job? = null
    private var dialog: AlertDialog? = null
    private var files = emptyList<String>()
    private var selectedFile: String? = null

    private val realtime get() = binding.logMode.checkedButtonId != binding.historyMode.id

    init {
        binding.logMode.addOnButtonCheckedListener { _, _, checked -> if (checked) showMode() }
        binding.logClearButton.setOnClickListener {
            synchronized(liveLines) { liveLines.clear() }
            showText("")
        }
        binding.logFileButton.setOnClickListener { chooseFile() }
        binding.logRefreshButton.setOnClickListener { loadHistory(refreshList = true) }
    }

    fun start(page: CoroutineScope, transport: NapCatTransport) {
        scope = page
        this.transport = transport
        showMode()
    }

    fun stop() {
        scope = null
        stopLive()
        transport = null
        historyJob?.cancel()
        dialog?.dismiss()
        dialog = null
    }

    fun reset() {
        stop()
        synchronized(liveLines) { liveLines.clear() }
        selectedFile = null
        files = emptyList()
        showText("")
    }

    private fun showMode() {
        val realtime = realtime
        binding.logFileButton.isVisible = !realtime
        binding.logRefreshButton.isVisible = !realtime
        binding.logClearButton.isVisible = realtime
        binding.logStatus.isVisible = realtime
        binding.logHorizontal.scrollTo(0, 0)
        if (realtime) {
            historyJob?.cancel()
            showText(snapshot(), followEnd = true)
            startLive()
        } else {
            stopLive()
            showText("")
            loadHistory(refreshList = true)
        }
    }

    private fun startLive() {
        if (liveJob?.isActive == true) return
        val transport = transport ?: return
        liveJob = scope?.launch {
            var attemptedReauthentication = false
            while (isActive) {
                val credential = currentCredential() ?: return@launch
                binding.logStatus.text = "正在连接实时日志…"
                try {
                    val reason = listen(transport, credential)
                    if (reason.isEmpty()) return@launch
                    if (reason == LOG_UNAUTHORIZED) {
                        if (attemptedReauthentication) throw NapCatUnauthorizedException()
                        attemptedReauthentication = true
                        reauthenticate(credential)
                        continue
                    }
                    attemptedReauthentication = false
                    binding.logStatus.text = reason
                } catch (error: CancellationException) {
                    throw error
                } catch (error: Exception) {
                    if (authenticationError(error)) return@launch
                    binding.logStatus.text = error.message ?: "无法连接 NapCat 实时日志"
                }
                delay(5_000)
            }
        }
    }

    private suspend fun listen(transport: NapCatTransport, credential: String): String = coroutineScope {
        val id = Any()
        val closed = CompletableDeferred<String>()
        val updates = Channel<Unit>(Channel.CONFLATED)
        val renderer = launch {
            for (update in updates) {
                delay(150)
                binding.logStatus.text = "正在接收实时日志"
                showText(snapshot(), followEnd = !binding.logVertical.canScrollVertically(1))
            }
        }
        synchronized(liveLines) { stream = id }
        try {
            transport.startNapCatLogStream(credential, object : NapCatLogListener {
                override fun onLogLine(line: String) {
                    synchronized(liveLines) {
                        if (stream !== id) return
                        if (liveLines.size == LIVE_LINES) liveLines.removeFirst()
                        liveLines.addLast(displayLine(line))
                    }
                    updates.trySend(Unit)
                }

                override fun onClosed(reason: String) {
                    closed.complete(reason)
                }
            })
            closed.await().also {
                showText(snapshot(), followEnd = !binding.logVertical.canScrollVertically(1))
            }
        } finally {
            renderer.cancel()
            updates.close()
            val stillCurrent = synchronized(liveLines) {
                (stream === id).also { if (it) stream = null }
            }
            if (stillCurrent) transport.stopNapCatLogStream()
        }
    }

    private fun stopLive() {
        liveJob?.cancel()
        liveJob = null
        val running = synchronized(liveLines) {
            (stream != null).also { stream = null }
        }
        if (running) transport?.stopNapCatLogStream()
    }

    private fun snapshot(): String = synchronized(liveLines) { liveLines.joinToString("\n") }

    private fun loadHistory(refreshList: Boolean) {
        historyJob?.cancel()
        historyJob = scope?.launch {
            binding.logFileButton.isEnabled = false
            binding.logRefreshButton.isEnabled = false
            binding.logFileButton.text = "正在读取日志…"
            try {
                if (refreshList) files = listFiles()
                val file = selectedFile?.takeIf { it in files } ?: files.firstOrNull()
                selectedFile = file
                binding.logFileButton.text = file ?: "暂无日志文件"
                if (file == null) {
                    showText("暂无历史日志")
                } else {
                    val raw = readFile(file)
                    val tail = withContext(Dispatchers.Default) { historyTail(raw) }
                    showText(tail.ifEmpty { "日志文件为空" }, followEnd = true)
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                if (!authenticationError(error)) showText(error.message ?: "无法读取历史日志")
                binding.logFileButton.text = selectedFile ?: "选择日志文件"
            } finally {
                binding.logFileButton.isEnabled = files.isNotEmpty()
                binding.logRefreshButton.isEnabled = true
            }
        }
    }

    private fun chooseFile() {
        if (files.isEmpty()) return
        val choices = files
        dialog = MaterialAlertDialogBuilder(activity)
            .setTitle("选择历史日志")
            .setSingleChoiceItems(choices.toTypedArray(), choices.indexOf(selectedFile)) { popup, index ->
                selectedFile = choices[index]
                popup.dismiss()
                showText("")
                loadHistory(refreshList = false)
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun showText(text: String, followEnd: Boolean = false) {
        binding.logText.text = text
        if (followEnd) {
            binding.logVertical.post {
                val scroll = binding.logVertical
                scroll.scrollTo(0, scroll.getChildAt(0).height - scroll.height)
            }
        } else if (text.isEmpty()) {
            binding.logVertical.scrollTo(0, 0)
        }
    }

    private companion object {
        const val LIVE_LINES = 300
        const val HISTORY_LINES = 400
        const val DISPLAY_LINE_LIMIT = 1024
        const val LOG_UNAUTHORIZED = "NapCat 日志鉴权已过期"
        val colorEscape = Regex("\u001b\\[[0-9;]*m")

        fun displayLine(line: String): String {
            val shortened = line.take(DISPLAY_LINE_LIMIT).replace(colorEscape, "")
            return if (line.length > DISPLAY_LINE_LIMIT) "$shortened…" else shortened
        }

        fun historyTail(raw: String): String {
            var end = raw.length
            if (end > 0 && raw[end - 1] == '\n') end--
            if (end > 0 && raw[end - 1] == '\r') end--
            var start = end
            repeat(HISTORY_LINES) {
                start = raw.lastIndexOf('\n', start - 1)
                if (start == -1) return raw.substring(0, end).lineSequence().joinToString("\n", transform = ::displayLine)
            }
            return raw.substring(start + 1, end).lineSequence().joinToString("\n", transform = ::displayLine)
        }
    }
}
