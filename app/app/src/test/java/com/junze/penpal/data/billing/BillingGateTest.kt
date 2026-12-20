package com.junze.penpal.data.billing

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * A6: anonymous (unregistered) users must be guided to register
 * before any purchase flow — `launchBillingFlow` must never run for
 * them (the backend would refuse verification with 403
 * `billing_registration_required`, after Play took the money).
 *
 * The gate decision itself is pure ([BillingGate]); the screen
 * routes taps by it and BillingManager re-checks it before
 * launching / restoring / verifying. These tests pin the decision:
 * only a signed-in email account may launch a purchase, everything
 * else fails closed to REGISTER_FIRST.
 */
class BillingGateTest {

    @Test
    fun registeredAccount_mayLaunchPurchase() {
        assertTrue(BillingGate.isRegisteredAccount("reader@example.com"))
        assertEquals(
            BillingGate.PurchaseAction.LAUNCH_PURCHASE,
            BillingGate.purchaseAction(isRegistered = true)
        )
        assertEquals(
            BillingGate.PurchaseAction.LAUNCH_PURCHASE,
            BillingGate.purchaseActionForEmail("reader@example.com")
        )
    }

    @Test
    fun anonymous_neverLaunchesPurchase_registersFirst() {
        // Never registered: no stored account email.
        assertFalse(BillingGate.isRegisteredAccount(null))
        assertEquals(
            BillingGate.PurchaseAction.REGISTER_FIRST,
            BillingGate.purchaseAction(isRegistered = false)
        )
        assertEquals(
            BillingGate.PurchaseAction.REGISTER_FIRST,
            BillingGate.purchaseActionForEmail(null)
        )
    }

    @Test
    fun signedOutOrBlankEmail_failsClosed() {
        // Signing out clears the stored email; a blank value (corrupt
        // / partially written prefs) must not count as registered.
        assertFalse(BillingGate.isRegisteredAccount(""))
        assertFalse(BillingGate.isRegisteredAccount("   "))
        assertEquals(
            BillingGate.PurchaseAction.REGISTER_FIRST,
            BillingGate.purchaseActionForEmail("")
        )
        assertEquals(
            BillingGate.PurchaseAction.REGISTER_FIRST,
            BillingGate.purchaseActionForEmail("   ")
        )
    }
}
