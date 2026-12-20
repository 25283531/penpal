package com.junze.penpal.data.billing

/**
 * A6 client-side gate: subscription benefits bind to a registered
 * email account (the backend answers anonymous billing calls with
 * 403 `billing_registration_required`), so an anonymous / signed-out
 * user must be guided to register or sign in BEFORE any purchase
 * flow starts. In particular `launchBillingFlow` must never run for
 * them — paying first and being refused at verification would take
 * money for an entitlement the server will not grant.
 *
 * Pure logic (no Android types) so the decision is unit-testable:
 * the subscription screen uses [purchaseAction] to route a tap, and
 * [BillingManager] re-checks [isRegisteredAccount] as a second,
 * authoritative gate right before launching / restoring / verifying,
 * so no caller can bypass the screen-level routing.
 */
object BillingGate {

    /** What a subscribe / restore tap should do. */
    enum class PurchaseAction {
        /** Registered: the Play purchase flow may start. */
        LAUNCH_PURCHASE,

        /** Anonymous / signed out: go to the register / sign-in flow
         * instead; never launch the Play sheet. */
        REGISTER_FIRST
    }

    /**
     * Registered means a stored email account is signed in on this
     * device — the same signal the rest of the app uses
     * (`SettingsStore.accountEmail`, surfaced in MainActivity as
     * `isRegistered`). Null (never registered, or signed out) and
     * blank both fail closed: when in doubt, ask for registration
     * rather than risk launching a payment that cannot be granted.
     */
    fun isRegisteredAccount(accountEmail: String?): Boolean =
        !accountEmail.isNullOrBlank()

    /** Route a purchase tap from the registration state. */
    fun purchaseAction(isRegistered: Boolean): PurchaseAction =
        if (isRegistered) PurchaseAction.LAUNCH_PURCHASE
        else PurchaseAction.REGISTER_FIRST

    /** Route a purchase tap straight from the stored account email. */
    fun purchaseActionForEmail(accountEmail: String?): PurchaseAction =
        purchaseAction(isRegisteredAccount(accountEmail))

    /**
     * C5: whether one tier/period subscribe button is enabled.
     *
     * A user who already holds a paid subscription must not buy a
     * second one from this page — member/premium and monthly/yearly
     * are mutually exclusive here, so EVERY purchase entry (the
     * current product included) is disabled while
     * [hasPaidSubscription] is true; changing tier/period or
     * cancelling goes through the app store's subscription
     * management instead (the screen shows that guidance). Buying
     * a second product in-app would stack two subscriptions and
     * double-charge.
     *
     * Without a paid subscription the pre-C5 rules stand: the
     * current product stays disabled, a registered user needs a
     * real Play price ([hasPrice]) before buying, and an anonymous
     * user's tap stays live so it can guide to registration (A6)
     * instead of dead-ending on a disabled button.
     */
    fun isSubscribeButtonEnabled(
        hasPaidSubscription: Boolean,
        isCurrentProduct: Boolean,
        isRegistered: Boolean,
        hasPrice: Boolean
    ): Boolean =
        !hasPaidSubscription && !isCurrentProduct && (!isRegistered || hasPrice)
}
