package io.xclaw.mobile

import org.junit.Assert.*
import org.junit.Test

class NapCatPanelsTest {
    @Test fun contactsSearchMatchesNamesIdsAndSubtitles() {
        val alice = NapCatContactItem("id-a", "Alice", "好友")
        val bob = NapCatContactItem("id-b", "Bob", "Family")
        val contacts = listOf(alice, bob)
        assertEquals(contacts, filterNapCatContacts(contacts, " "))
        assertEquals(listOf(alice), filterNapCatContacts(contacts, " ALICE "))
        assertEquals(listOf(bob), filterNapCatContacts(contacts, "id-b"))
        assertEquals(listOf(bob), filterNapCatContacts(contacts, "family"))
        assertTrue(filterNapCatContacts(contacts, "missing").isEmpty())
    }

    @Test fun qrConfirmationOnlyAppliesToPendingLogin() {
        val pending = NapCatLoginStatus(false, false, "qrcode_scanned", true, false, "", "")
        assertTrue(pending.awaitingConfirmation())
        assertTrue(pending.copy(loginPhase = "initializing", qrLoginAccepted = false).awaitingConfirmation())
        assertFalse(pending.copy(isLogin = true).awaitingConfirmation())
        assertFalse(pending.copy(isOffline = true).awaitingConfirmation())
        assertFalse(pending.copy(loginPhase = "", qrLoginAccepted = false).awaitingConfirmation())
    }

    @Test fun onlySelectedTabIsVisibleWhenContentIsReady() {
        for (tab in NapCatTab.entries) {
            val visibility = NapCatTabVisibility(tab, ready = true)
            assertTrue(visibility.showTabs)
            assertEquals(tab == NapCatTab.STATUS, visibility.showStatus)
            assertEquals(tab == NapCatTab.CONFIG, visibility.showConfig)
            assertEquals(tab == NapCatTab.LOGS, visibility.showLogs)
        }
    }

    @Test fun authenticationAndLoadingHideEveryTabIncludingLogs() {
        for (tab in NapCatTab.entries) {
            val visibility = NapCatTabVisibility(tab, ready = false)
            assertFalse(visibility.showTabs)
            assertFalse(visibility.showStatus)
            assertFalse(visibility.showConfig)
            assertFalse(visibility.showLogs)
        }
    }
}
