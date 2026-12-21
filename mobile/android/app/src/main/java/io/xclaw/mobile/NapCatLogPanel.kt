package io.xclaw.mobile

import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.isVisible
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowCompat
import androidx.core.widget.doAfterTextChanged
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
    private var historyLines = emptyList<String>()
    private var historyMessage = ""
    private var pausedLines: List<String>? = null

    private val realtime get() = binding.logMode.checkedButtonId != binding.historyMode.id

    init {
        binding.logMode.addOnButtonCheckedListener { _, _, checked -> if (checked) showMode() }
        binding.logLevel.setOnCheckedStateChangeListener { _, _ -> renderLogs(followEnd = pausedLines == null) }
        binding.logSearch.doAfterTextChanged {
            updateSearchButton()
            renderLogs(followEnd = pausedLines == null)
        }
        binding.logSearchToggle.setOnClickListener {
            showSearch(!binding.logSearchLayout.isVisible)
        }
        binding.logClearButton.setOnClickListener {
            synchronized(liveLines) { liveLines.clear() }
            if (pausedLines != null) pausedLines = emptyList()
            renderLogs()
        }
        binding.logPauseButton.setOnClickListener {
            pausedLines = if (pausedLines == null) snapshot().map(::napCatDisplayLine) else null
            updatePauseButton()
            renderLogs(followEnd = pausedLines == null)
        }
        binding.logCopyButton.setOnClickListener {
            val displayed = binding.logText.text.toString()
            if (binding.logCopyButton.isEnabled && displayed.isNotBlank()) {
                activity.copyNapCatText("NapCat 日志", displayed)
                activity.toast("已复制日志")
            }
        }
        binding.logFileButton.setOnClickListener { chooseFile() }
        binding.logRefreshButton.setOnClickListener { loadHistory(refreshList = true) }
    }

    fun start(page: CoroutineScope, transport: NapCatTransport) {
        if (scope === page && this.transport === transport) return
        scope = page
        this.transport = transport
        showMode()
    }

    fun stop() {
        scope = null
        stopLive()
        transport = null
        historyJob?.cancel()
        historyJob = null
        if (binding.logSearch.hasFocus()) {
            binding.logSearch.clearFocus()
            WindowCompat.getInsetsController(activity.window, binding.root).hide(WindowInsetsCompat.Type.ime())
        }
        dialog?.dismiss()
        dialog = null
    }

    fun reset() {
        stop()
        synchronized(liveLines) { liveLines.clear() }
        selectedFile = null
        files = emptyList()
        pausedLines = null
        historyLines = emptyList()
        historyMessage = ""
        binding.logSearch.text?.clear()
        showSearch(false)
        binding.logLevel.check(R.id.log_level_all)
        updatePauseButton()
        renderLogs()
    }

    private fun showSearch(expanded: Boolean) {
        if (!expanded && binding.logSearch.hasFocus()) {
            binding.logSearch.clearFocus()
            WindowCompat.getInsetsController(activity.window, binding.root).hide(WindowInsetsCompat.Type.ime())
        }
        binding.logSearchLayout.isVisible = expanded
        updateSearchButton()
    }

    private fun updateSearchButton() {
        binding.logSearchToggle.text = when {
            binding.logSearchLayout.isVisible -> "收起 ▴"
            !binding.logSearch.text.isNullOrBlank() -> "已筛选 ▾"
            else -> "搜索 ▾"
        }
    }

    private fun showMode() {
        val realtime = realtime
        binding.logFileButton.isVisible = !realtime
        binding.logRefreshButton.isVisible = !realtime
        binding.logClearButton.isVisible = realtime
        binding.logStatus.isVisible = realtime
        updatePauseButton()
        binding.logHorizontal.scrollTo(0, 0)
        if (realtime) {
            historyJob?.cancel()
            renderLogs(followEnd = pausedLines == null)
            startLive()
        } else {
            stopLive()
            renderLogs()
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
                renderLiveUpdate()
            }
        }
        synchronized(liveLines) { stream = id }
        try {
            transport.startNapCatLogStream(credential, object : NapCatLogListener {
                override fun onLogLine(line: String) {
                    synchronized(liveLines) {
                        if (stream !== id) return
                        if (liveLines.size == LIVE_LINES) liveLines.removeFirst()
                        liveLines.addLast(line)
                    }
                    updates.trySend(Unit)
                }

                override fun onClosed(reason: String) {
                    closed.complete(reason)
                }
            })
            closed.await().also { renderLiveUpdate() }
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

    private fun snapshot(): List<String> = synchronized(liveLines) { liveLines.toList() }

    private fun renderLiveUpdate() {
        if (realtime && pausedLines == null) renderLogs(followEnd = !binding.logVertical.canScrollVertically(1))
    }

    private fun updatePauseButton() {
        binding.logPauseButton.isVisible = realtime
        binding.logPauseButton.text = if (pausedLines == null) "暂停" else "继续"
    }

    private fun loadHistory(refreshList: Boolean) {
        historyJob?.cancel()
        historyJob = scope?.launch {
            binding.logFileButton.isEnabled = false
            binding.logRefreshButton.isEnabled = false
            binding.logFileButton.text = "正在读取日志…"
            setHistory(emptyList(), "正在读取日志…")
            try {
                if (refreshList) files = listFiles()
                val file = selectedFile?.takeIf { it in files } ?: files.firstOrNull()
                selectedFile = file
                binding.logFileButton.text = file ?: "暂无日志文件"
                if (file == null) {
                    setHistory(emptyList(), "暂无历史日志")
                } else {
                    val raw = readFile(file)
                    val tail = withContext(Dispatchers.Default) { napCatHistoryTail(raw) }
                    setHistory(tail, "日志文件为空")
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                if (!authenticationError(error)) setHistory(emptyList(), error.message ?: "无法读取历史日志")
                binding.logFileButton.text = selectedFile ?: "选择日志文件"
            } finally {
                if (isActive) {
                    binding.logFileButton.isEnabled = files.isNotEmpty()
                    binding.logRefreshButton.isEnabled = true
                }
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
                loadHistory(refreshList = false)
            }
            .setNegativeButton("取消", null)
            .showSecure()
    }

    private fun setHistory(lines: List<String>, message: String) {
        historyLines = lines
        historyMessage = message
        renderLogs(followEnd = true)
    }

    private fun renderLogs(followEnd: Boolean = false) {
        val lines = if (realtime) pausedLines ?: snapshot() else historyLines
        val level = when (binding.logLevel.checkedChipId) {
            R.id.log_level_info -> NapCatLogLevel.INFO
            R.id.log_level_warn -> NapCatLogLevel.WARN
            R.id.log_level_error -> NapCatLogLevel.ERROR
            else -> null
        }
        val text = filterNapCatLogs(lines, level, binding.logSearch.text?.toString().orEmpty())
        binding.logCopyButton.isEnabled = text.isNotBlank()
        val emptyMessage = when {
            lines.isEmpty() -> if (realtime) "" else historyMessage
            else -> "没有匹配的日志"
        }
        binding.logText.text = text.ifBlank { emptyMessage }
        if (followEnd && text.isNotBlank()) {
            binding.logVertical.post {
                val scroll = binding.logVertical
                if (!realtime || pausedLines == null) {
                    scroll.scrollTo(0, scroll.getChildAt(0).height - scroll.height)
                }
            }
        } else if (text.isBlank()) {
            binding.logVertical.scrollTo(0, 0)
        }
    }

    private companion object {
        const val LIVE_LINES = 300
        const val LOG_UNAUTHORIZED = "NapCat 日志鉴权已过期"
    }
}
