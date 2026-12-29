package io.xclaw.mobile

import android.app.Application
import android.content.Context
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE, application = Application::class)
class ServerProfileStoreTest {
    private val app: Application get() = RuntimeEnvironment.getApplication()
    private val prefs get() = app.getSharedPreferences("fixture", Context.MODE_PRIVATE)
    private val store get() = SecureConfigStore { prefs }

    @Before fun reset() { prefs.edit().clear().commit() }

    @Test fun savesSkinAndThemeWithoutOverwritingConnectionOrPreferences() {
        val previous = store.load().getOrThrow().copy(
            targetUrl = "https://fixture.invalid",
            diagnosticAlertsEnabled = true,
        )
        assertEquals("signal", previous.dashboardSkin)
        store.save(previous).getOrThrow()
        store.saveAppearance("dark", "terracotta").getOrThrow()
        assertEquals(previous.copy(themeMode = "dark", dashboardSkin = "terracotta"), store.load().getOrThrow())
        store.saveDashboardSkin("ocean").getOrThrow()
        assertEquals(previous.copy(themeMode = "dark", dashboardSkin = "ocean"), store.load().getOrThrow())
        store.saveAppearance("unknown", "unknown").getOrThrow()
        assertEquals(previous, store.load().getOrThrow())
    }

    @Test fun migratesEveryLegacyFieldAndGlobalPreference() {
        prefs.edit().putString("targetUrl", "https://fixture.invalid")
            .putString("dashboardToken", "fixture-dashboard").putString("tailscaleAuthKey", "fixture-auth")
            .putString("hostname", "fixture-node").putString("fallbackDnsServers", "192.0.2.1")
            .putString("napcatUrl", "https://napcat.invalid").putString("napcatToken", "fixture-napcat")
            .putString("updateSource", "https://update.invalid").putBoolean("biometricLockEnabled", true).commit()
        val loaded = store.load().getOrThrow()
        assertEquals(MobileConfig(
            targetUrl = "https://fixture.invalid", dashboardToken = "fixture-dashboard", tailscaleAuthKey = "fixture-auth",
            hostname = "fixture-node", fallbackDnsServers = "192.0.2.1", napcatUrl = "https://napcat.invalid",
            napcatToken = "fixture-napcat", updateSource = "https://update.invalid", biometricLockEnabled = true,
        ), loaded)
        assertEquals(listOf(loaded.toProfile()), store.loadProfiles().getOrThrow().profiles)
        assertEquals("fixture-napcat", store.loadNapCatToken().getOrThrow())
        assertTrue(prefs.contains("profiles"))
        assertFalse(prefs.contains("napcatToken"))
        assertEquals(loaded, store.load().getOrThrow())
    }

    @Test fun activeProfileIsolationAndPreferencePersistence() {
        val default = store.load().getOrThrow().copy(
            dashboardToken = "fixture-one", napcatToken = "fixture-napcat-one", biometricLockEnabled = true,
            biometricRelockTimeoutMs = 300_000, screenSecurityEnabled = false, themeMode = "dark",
            diagnosticAlertsEnabled = true, diagnosticAlertIntervalMinutes = 15,
        )
        store.save(default).getOrThrow()
        val other = ServerProfile("second", "第二个服务器", targetUrl = "https://second.invalid", napcatToken = "fixture-two")
        store.addProfile(other).getOrThrow()
        assertEquals(default, store.load().getOrThrow())
        store.switchProfile(other.id).getOrThrow()
        assertEquals(other.applyTo(default), store.load().getOrThrow())
        store.saveNapCatToken("fixture-updated").getOrThrow()
        assertEquals("fixture-updated", store.loadNapCatToken().getOrThrow())
        assertTrue(store.save(default).isFailure)
        assertTrue(store.saveNapCatToken("fixture-stale", "default").isFailure)
        val saved = store.load().getOrThrow().copy(profileName = "已重命名")
        store.save(saved).getOrThrow()
        assertEquals(saved, store.load().getOrThrow())
        store.switchProfile("default").getOrThrow()
        assertEquals(default, store.load().getOrThrow())
        store.switchProfile(other.id).getOrThrow()
        store.deleteProfile(other.id).getOrThrow()
        assertEquals(default, store.load().getOrThrow())
        assertTrue(store.deleteProfile("default").isFailure)
    }

    @Test fun rejectsDuplicateInvalidAndMissingIdsWithoutChangingData() {
        val original = store.loadProfiles().getOrThrow()
        assertTrue(store.addProfile(ServerProfile("default", "重复")).isFailure)
        assertTrue(store.addProfile(ServerProfile("", "无效")).isFailure)
        assertTrue(store.switchProfile("missing").isFailure)
        assertTrue(store.deleteProfile("missing").isFailure)
        assertEquals(original, store.loadProfiles().getOrThrow())
        assertEquals(original, ProfileStoreData.decode(original.encode()))
    }

    @Test fun doesNotOverwriteMalformedMigratedData() {
        prefs.edit().putString("profiles", "{").commit()
        assertTrue(store.load().isFailure)
        assertTrue(store.loadProfiles().isFailure)
        assertEquals("{", prefs.getString("profiles", null))
    }
    @Test fun stateDirectoriesKeepDefaultAndIsolateProfiles() {
        assertEquals("tsnet", profileStateDirectoryName("default"))
        assertEquals("tsnet-second", profileStateDirectoryName("second"))
        val sanitized = profileStateDirectoryName("../unsafe")
        assertTrue(sanitized.matches(Regex("tsnet-[A-Za-z0-9_-]+")))
        assertNotEquals(sanitized, profileStateDirectoryName("___unsafe"))
        assertTrue(runCatching { profileStateDirectoryName("") }.isFailure)
    }

    @Test fun themeChangeKeepsProfileAndOtherPreferences() {
        val config = store.load().getOrThrow().copy(napcatToken = "fixture-token", diagnosticAlertsEnabled = true)
        store.save(config).getOrThrow()
        store.saveThemeMode("dark").getOrThrow()
        assertEquals(config.copy(themeMode = "dark"), store.load().getOrThrow())
        store.saveThemeMode("invalid").getOrThrow()
        assertEquals(config, store.load().getOrThrow())
    }
    @Test fun invalidProfileMutationDoesNotSaveCurrentFormPartially() {
        val before = store.load().getOrThrow()
        val changed = before.copy(dashboardToken = "fixture-changed", biometricLockEnabled = true)
        assertTrue(store.updateProfiles(changed) { it.switch("missing") }.isFailure)
        assertEquals(before, store.load().getOrThrow())
        val other = ServerProfile("other", "第二个服务器")
        store.updateProfiles(changed) { it.add(other).switch(other.id) }.getOrThrow()
        assertEquals(other.applyTo(changed), store.load().getOrThrow())
        store.switchProfile("default").getOrThrow()
        assertEquals(changed, store.load().getOrThrow())
    }

    @Test fun immediatePreferencesDoNotPersistUnsavedConnectionFields() {
        val saved = store.load().getOrThrow().copy(
            targetUrl = "https://fixture.invalid",
            dashboardToken = "fixture-dashboard",
            napcatToken = "fixture-napcat",
            updateSource = "https://updates.invalid",
        )
        store.save(saved).getOrThrow()
        val draft = saved.copy(
            targetUrl = "invalid input",
            dashboardToken = "fixture-draft",
            napcatToken = "fixture-draft",
            updateSource = "invalid update source",
            biometricLockEnabled = true,
            biometricRelockTimeoutMs = 0,
            screenSecurityEnabled = false,
            themeMode = "dark",
            dashboardSkin = "graphite",
            diagnosticAlertsEnabled = true,
            diagnosticAlertIntervalMinutes = 15,
        )
        val expected = saved.copy(
            biometricLockEnabled = true,
            biometricRelockTimeoutMs = 0,
            screenSecurityEnabled = false,
            themeMode = "dark",
            dashboardSkin = "graphite",
            diagnosticAlertsEnabled = true,
            diagnosticAlertIntervalMinutes = 15,
        )
        assertEquals(expected, store.savePreferences(draft).getOrThrow())
        assertEquals(expected, store.load().getOrThrow())
        val other = ServerProfile("other", "另一服务器")
        store.addProfile(other).getOrThrow()
        store.switchProfile(other.id).getOrThrow()
        assertEquals(other.applyTo(expected), store.load().getOrThrow())
        assertTrue(store.savePreferences(draft.copy(themeMode = "light")).isFailure)
        assertEquals(other.applyTo(expected), store.load().getOrThrow())
    }
}
