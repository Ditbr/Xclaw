package io.xclaw.mobile

import android.app.Application
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE, application = Application::class)
class MainActivityTest {
    private val origin = "http://127.0.0.1:8080"

    @Test
    fun allowsBothDashboardPagesWithQueryAndFragment() {
        for (path in listOf("/", "/classic")) {
            for (suffix in listOf("", "?theme=dark", "#diagnostics", "?theme=light#home")) {
                val url = "$origin$path$suffix"
                assertTrue(url, MainActivity.isDashboardPage(url, origin))
            }
        }
    }

    @Test
    fun rejectsOtherPathsAndOrigins() {
        listOf(
            null, "", origin, "$origin/classic/", "$origin/classic/other",
            "$origin/classical", "$origin/Classic", "$origin/api/overview",
            "$origin/__xclaw_app/bootstrap", "http://127.0.0.1:8081/classic",
            "https://127.0.0.1:8080/classic", "http://dashboard.invalid/classic",
            "http://dashboard.invalid/", "http://127.0.0.1:8080@dashboard.invalid/classic",
        ).forEach { url -> assertFalse(url, MainActivity.isDashboardPage(url, origin)) }
        assertFalse(MainActivity.isDashboardPage("$origin/classic", "$origin/"))
    }
}
