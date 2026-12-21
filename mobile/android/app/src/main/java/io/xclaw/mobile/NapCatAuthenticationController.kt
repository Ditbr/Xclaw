package io.xclaw.mobile

import androidx.core.view.isVisible
import io.xclaw.mobile.databinding.ActivityNapcatBinding
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

internal class NapCatAuthenticationController(
    private val activity: NapCatActivity,
    private val binding: ActivityNapcatBinding,
    private val store: SecureConfigStore,
    private val showAuth: (String, Boolean) -> Unit,
    private val onAuthenticated: suspend () -> Unit,
) {
    lateinit var api: NapCatApiClient
        private set
    var credential: String? = null
        private set
    private var tokenHash: String? = null
    private var profileId = "default"
    private val requestLock = Mutex()

    fun configure(transport: NapCatTransport, profileId: String) {
        api = NapCatApiClient(transport)
        this.profileId = profileId
    }

    fun clearSession() {
        credential = null
        tokenHash = null
    }

    fun clearCredential() { credential = null }
    fun clearHash() { tokenHash = null }

    suspend fun loginSaved(): Boolean {
        val hash = tokenHash ?: withContext(Dispatchers.IO) { loadSavedHash() }
        if (hash == null) {
            showAuth("请输入 NapCat WebUI Token。", false)
            return false
        }
        tokenHash = hash
        return acceptLogin(withContext(Dispatchers.IO) { api.loginWithHash(hash) })
    }

    private fun loadSavedHash(): String? = store.load().getOrThrow().let {
        check(it.profileId == profileId) { "服务器配置档已切换" }
        it.napcatToken
    }
        .takeIf(String::isNotBlank)?.let(api::hashToken)

    fun handleAuthenticationError(error: Exception): Boolean {
        when (error) {
            is NapCatTwoFactorRequiredException -> showAuth("请输入 6 位动态验证码。", true)
            is NapCatUnauthorizedException -> {
                tokenHash = null
                showAuth("NapCat 鉴权已过期，请重新输入 Token。", false)
            }
            is NapCatLoginRejectedException -> {
                if (!binding.totpField.isVisible) tokenHash = null
                showAuth(error.message.orEmpty(), binding.totpField.isVisible)
            }
            else -> return false
        }
        return true
    }

    private fun acceptLogin(result: NapCatAuthentication): Boolean = when (result) {
        is NapCatAuthentication.Authenticated -> {
            credential = result.credential
            true
        }
        NapCatAuthentication.RequiresTwoFactor -> {
            showAuth("请输入 6 位动态验证码。", true)
            false
        }
    }

    suspend fun submitAuthentication() {
        if (!binding.authButton.isEnabled) return
        val input = binding.napcatTokenInput.text
        val typedToken = input?.toString()?.trim().orEmpty()
        val hasTypedToken = typedToken.isNotBlank()
        val twoFactor = binding.totpField.isVisible
        val totp = binding.totpInput.text?.toString().orEmpty()
        if (twoFactor && (totp.length != 6 || totp.any { it !in '0'..'9' })) {
            binding.authMessage.text = "请输入 6 位数字验证码。"
            return
        }
        setAuthEnabled(false)
        val save = binding.saveToken.isChecked && hasTypedToken
        try {
            val hash = when {
                hasTypedToken -> api.hashToken(typedToken)
                tokenHash != null -> tokenHash
                twoFactor -> withContext(Dispatchers.IO) { loadSavedHash() }
                else -> null
            }
            if (hash == null) {
                binding.authMessage.text = "请输入 NapCat WebUI Token。"
                return
            }
            tokenHash = hash
            val result = withContext(Dispatchers.IO) { api.loginWithHash(hash, totp) }
            if (!acceptLogin(result)) return
            if (save) {
                val tokenToSave = typedToken
                input?.clear()
                val saved = withContext(Dispatchers.IO) { store.saveNapCatToken(tokenToSave, profileId).isSuccess }
                if (!saved) activity.toast("无法保存 NapCat Token")
            }
            binding.napcatTokenInput.text?.clear()
            binding.totpInput.text?.clear()
            onAuthenticated()
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            if (!handleAuthenticationError(error)) binding.authMessage.text = error.message ?: "无法登录 NapCat"
        } finally {
            setAuthEnabled(true)
        }
    }

    private fun setAuthEnabled(enabled: Boolean) {
        binding.authButton.isEnabled = enabled
        binding.napcatTokenInput.isEnabled = enabled
        binding.totpInput.isEnabled = enabled
        binding.saveToken.isEnabled = enabled
    }

    suspend fun <T> authorized(operation: (String) -> T): T = requestLock.withLock {
        val current = credential ?: throw NapCatUnauthorizedException()
        val knownHash = tokenHash
        val jobContext = currentCoroutineContext()
        val result = withContext(Dispatchers.IO) {
            api.withFreshCredential(current, reauthenticate = {
                jobContext.ensureActive()
                val hash = knownHash ?: loadSavedHash() ?: throw NapCatUnauthorizedException()
                api.loginWithHash(hash)
            }) {
                jobContext.ensureActive()
                operation(it)
            }
        }
        if (credential != current) throw CancellationException("NapCat 会话已切换")
        credential = result.credential
        result.value
    }

    suspend fun renewLogCredential(expired: String) {
        authorized { current -> if (current == expired) throw NapCatUnauthorizedException() }
    }

    suspend fun <T> request(showError: (String) -> Unit, block: suspend () -> T): T? = try {
        block()
    } catch (error: CancellationException) {
        throw error
    } catch (error: Exception) {
        if (!handleAuthenticationError(error)) showError(error.message ?: "无法访问 NapCat")
        null
    }

}
