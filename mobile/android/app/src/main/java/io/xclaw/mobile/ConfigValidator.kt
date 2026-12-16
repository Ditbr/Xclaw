package io.xclaw.mobile

import java.net.URI
import java.util.Locale

object ConfigValidator {
    fun normalizeTargetUrl(raw: String): Result<String> = runCatching {
        val uri = URI(raw.trim())
        val scheme = uri.scheme?.lowercase(Locale.ROOT)
        require((scheme == "http" || scheme == "https") && validHost(uri)) {
            "请输入有效的 HTTP 或 HTTPS 看板地址"
        }

        formatTargetUrl(uri, scheme, uri.rawPath.trimEnd('/'))
    }

    fun normalizeNapCatUrl(raw: String): Result<String> = normalizeTargetUrl(raw).map { normalized ->
        val uri = URI(normalized)
        val path = uri.rawPath
        val segment = path.substringAfterLast('/')
        if (URI("/$segment").path == "/webui") {
            formatTargetUrl(uri, uri.scheme, path.substringBeforeLast('/'))
        } else {
            normalized
        }
    }

    private fun formatTargetUrl(uri: URI, scheme: String, path: String): String = buildString {
        append(scheme).append("://").append(uri.rawAuthority).append(path)
        uri.rawQuery?.let { append('?').append(it) }
        uri.rawFragment?.let { append('#').append(it) }
    }

    private fun validHost(uri: URI): Boolean {
        val host = uri.host ?: return false
        if (uri.rawUserInfo != null || uri.rawAuthority.endsWith(':') ||
            (uri.port != -1 && uri.port !in 1..65535)
        ) return false
        if (host.startsWith('[')) return '%' !in host
        val name = host.removeSuffix(".")
        return name.length in 1..253 && name.split('.').all { it.length in 1..63 }
    }

    fun sanitizeHostname(raw: String): String =
        raw.trim().lowercase(Locale.ROOT)
            .replace(Regex("[^a-z0-9-]"), "-")
            .trim('-').take(63).trimEnd('-').ifEmpty { "xclaw-mobile" }

    fun isAllowedWebViewUrl(url: String?, proxyOrigin: String): Boolean {
        if (url == null || proxyOrigin.isEmpty()) return false
        return runCatching {
            val origin = URI(proxyOrigin)
            val authority = "127.0.0.1:${origin.port}"
            val page = URI(url)
            origin.scheme == "http" && origin.rawAuthority == authority &&
                origin.port in 1..65535 && origin.rawPath.isEmpty() &&
                origin.rawQuery == null && origin.rawFragment == null &&
                page.scheme == "http" && page.rawAuthority == authority
        }.getOrDefault(false)
    }
}
