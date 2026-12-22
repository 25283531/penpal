package com.junze.penpal.data.billing

import android.app.Activity
import android.content.Context
import com.android.billingclient.api.AcknowledgePurchaseParams
import com.android.billingclient.api.BillingClient
import com.android.billingclient.api.BillingClientStateListener
import com.android.billingclient.api.BillingFlowParams
import com.android.billingclient.api.BillingResult
import com.android.billingclient.api.PendingPurchasesParams
import com.android.billingclient.api.ProductDetails
import com.android.billingclient.api.Purchase
import com.android.billingclient.api.PurchasesUpdatedListener
import com.android.billingclient.api.QueryProductDetailsParams
import com.android.billingclient.api.QueryPurchasesParams
import com.android.billingclient.api.acknowledgePurchase
import com.android.billingclient.api.queryProductDetails
import com.android.billingclient.api.queryPurchasesAsync
import com.junze.penpal.data.api.EntitlementDto
import com.junze.penpal.data.prefs.SettingsStore
import com.junze.penpal.data.repository.PenpalRepository
import java.security.MessageDigest
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch

/**
 * The four subscription products, as created in Play Console.
 * Two tiers (member / premium) x two periods (monthly / yearly).
 * Prices are NEVER hard-coded anywhere in the app: the subscription
 * page shows [formattedPrice] from Play's ProductDetails, or a
 * "price unavailable" placeholder when Play returns nothing.
 */
object BillingProducts {
    const val MEMBER_MONTHLY = "penpal_member_monthly"
    const val PREMIUM_MONTHLY = "penpal_premium_monthly"
    const val MEMBER_YEARLY = "penpal_member_yearly"
    const val PREMIUM_YEARLY = "penpal_premium_yearly"

    val ALL: List<String> = listOf(
        MEMBER_MONTHLY, PREMIUM_MONTHLY, MEMBER_YEARLY, PREMIUM_YEARLY
    )

    /** "member" / "premium" for a product id, null for anything else. */
    fun tierOf(productId: String): String? = when (productId) {
        MEMBER_MONTHLY, MEMBER_YEARLY -> "member"
        PREMIUM_MONTHLY, PREMIUM_YEARLY -> "premium"
        else -> null
    }

    fun isYearly(productId: String): Boolean =
        productId == MEMBER_YEARLY || productId == PREMIUM_YEARLY
}

/** What the UI should tell the user about a purchase attempt. */
sealed interface BillingEvent {
    /** Backend verified the token; [entitlement] is the new truth. */
    data class Verified(val entitlement: EntitlementDto) : BillingEvent

    /** Payment is pending (e.g. cash / delayed method): not yet paid,
     * nothing is granted until Play reports PURCHASED. */
    data object Pending : BillingEvent

    /** User backed out of the Play sheet. */
    data object Cancelled : BillingEvent

    /** Play already owns this subscription for this Google account. */
    data object AlreadyOwned : BillingEvent

    /** Anything else failed; [responseCode] is Play's BillingResponseCode. */
    data class Failed(val responseCode: Int) : BillingEvent

    /** Play took the money but the backend could not verify (offline /
     * server error). The purchase is NOT acknowledged, so Play keeps
     * it and the next start / restore re-verifies the same token. */
    data object VerifyFailed : BillingEvent

    /** Anonymous / signed out: subscription benefits bind to an email
     * account, so the purchase was refused BEFORE the Play sheet
     * (A6). The UI guides the user to register / sign in instead. */
    data object RegistrationRequired : BillingEvent
}

/**
 * Google Play Billing client wrapper.
 *
 * Flow: connect -> queryProductDetails for the four subscriptions ->
 * launchBillingFlow -> PurchasesUpdatedListener receives the purchase
 * -> the purchaseToken is reported to the backend
 * (POST /api/v1/billing/google/verify) -> only after the backend
 * confirms the entitlement is the purchase acknowledged with Play.
 * The client grants nothing locally; the backend entitlement is the
 * single source of truth.
 *
 * On every successful connection the owned subscriptions are queried
 * (queryPurchasesAsync) and re-verified, which is both the
 * "restore purchase" path and the recovery path for a purchase whose
 * verification was interrupted (app killed, offline). The backend
 * verify endpoint must therefore be idempotent for a repeated token.
 *
 * One instance lives in PenpalApp for the process lifetime; [start]
 * is idempotent and is called from MainActivity so pending purchases
 * are picked up promptly.
 */
class BillingManager(
    context: Context,
    private val repository: PenpalRepository,
    private val settings: SettingsStore
) : PurchasesUpdatedListener {

    private val appContext = context.applicationContext
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)

    private val _products = MutableStateFlow<Map<String, ProductDetails>>(emptyMap())

    /** ProductDetails by product id; empty until Play answers (or when
     * the products do not exist in Play Console yet / no Play account). */
    val products: StateFlow<Map<String, ProductDetails>> = _products

    private val _isReady = MutableStateFlow(false)

    /** True while the BillingClient connection is up. */
    val isReady: StateFlow<Boolean> = _isReady

    private val _entitlement = MutableStateFlow<EntitlementDto?>(null)

    /** Last entitlement the backend confirmed (verify / entitlement
     * fetch). Null = never loaded; the UI falls back to membership
     * status and never invents a paid tier. */
    val entitlement: StateFlow<EntitlementDto?> = _entitlement

    private val _events = MutableSharedFlow<BillingEvent>(extraBufferCapacity = 8)
    val events: SharedFlow<BillingEvent> = _events

    private var billingClient: BillingClient? = null
    private var reconnectAttempts = 0

    /** SHA-256 of the device id, sent as obfuscatedAccountId so the
     * backend can reject a token bought for a different account.
     * Loaded once; null until the first DataStore read lands (a
     * purchase launched before that simply omits it, which the
     * backend accepts). */
    @Volatile
    private var obfuscatedAccountId: String? = null

    /**
     * A6 gate state: true only while a registered email account is
     * signed in (see [BillingGate]). Starts false and follows
     * [SettingsStore.accountEmail], so it fails closed until the
     * stored account is known, and signing out closes it again.
     * Checked before launching / restoring / verifying a purchase,
     * so no caller can reach `launchBillingFlow` anonymously even
     * if a screen forgets to route the tap to registration.
     */
    @Volatile
    private var isRegisteredAccount: Boolean = false

    init {
        scope.launch {
            settings.accountEmail.collect { email ->
                isRegisteredAccount = BillingGate.isRegisteredAccount(email)
            }
        }
        scope.launch {
            val deviceId = settings.getOrCreateDeviceId()
            if (deviceId.isNotBlank()) {
                obfuscatedAccountId = MessageDigest.getInstance("SHA-256")
                    .digest(deviceId.toByteArray(Charsets.UTF_8))
                    .joinToString("") { "%02x".format(it) }
            }
        }
    }

    /** Connect (idempotent) and, once connected, load products and
     * re-verify owned purchases. Safe to call on every screen open. */
    fun start() {
        val existing = billingClient
        if (existing != null && existing.isReady) {
            scope.launch {
                queryProducts()
                verifyOwnedPurchases(announce = false)
            }
            return
        }
        if (existing != null) return // connection already in flight
        // Play Billing Library 8.x (8.0.0; Play requires 8.0.0+ for
        // new submissions). 8.0.0 rather than a later 8.x on purpose:
        // billing-ktx 8.3.0 is compiled with Kotlin 2.2 (metadata
        // 2.2.0) and does not compile under this project's Kotlin
        // 2.0.21 (CI run 50973558112); taking it would force a
        // Kotlin/KSP/Compose cascade into this batch. Revisit when
        // Kotlin is upgraded for its own sake. Migration from 7.1.1: the removed APIs
        // (parameterless enablePendingPurchases, querySkuDetailsAsync,
        // queryPurchaseHistoryAsync, the String-skuType
        // queryPurchasesAsync overload) were never used here — this
        // code already used PendingPurchasesParams / ProductDetails /
        // QueryPurchasesParams. Pending purchases stay enabled for
        // one-time products exactly as before (the products sold are
        // subscriptions; PBL 8's optional prepaid-plan pending
        // support is not enabled — no prepaid base plans are sold,
        // and enabling it would change pending-delivery behaviour
        // untested). PBL 8's recommended enableAutoServiceReconnection
        // is deliberately NOT switched on in this batch: the bounded
        // manual reconnect in onBillingServiceDisconnected below is
        // the tested behaviour, and mixing both would double-drive
        // reconnection; revisit with a device + Play test track.
        val client = BillingClient.newBuilder(appContext)
            .setListener(this)
            .enablePendingPurchases(
                PendingPurchasesParams.newBuilder()
                    .enableOneTimeProducts()
                    .build()
            )
            .build()
        billingClient = client
        client.startConnection(object : BillingClientStateListener {
            override fun onBillingSetupFinished(result: BillingResult) {
                if (result.responseCode == BillingClient.BillingResponseCode.OK) {
                    reconnectAttempts = 0
                    _isReady.value = true
                    scope.launch {
                        queryProducts()
                        verifyOwnedPurchases(announce = false)
                    }
                } else {
                    _isReady.value = false
                    // Billing unavailable (no Play services / not a Play
                    // install): drop the client so a later start() can
                    // retry from scratch instead of holding a dead one.
                    billingClient = null
                }
            }

            override fun onBillingServiceDisconnected() {
                _isReady.value = false
                // Play service died: reconnect with a small bounded
                // backoff. Purchases are never lost by this — Play
                // re-delivers owned purchases on the next query.
                if (reconnectAttempts < MAX_RECONNECT_ATTEMPTS) {
                    reconnectAttempts++
                    scope.launch {
                        delay(RECONNECT_DELAY_MS * reconnectAttempts)
                        billingClient = null
                        start()
                    }
                } else {
                    billingClient = null
                }
            }
        })
    }

    /** End the connection. Process-lifetime in practice; provided for
     * completeness / tests. */
    fun end() {
        billingClient?.endConnection()
        billingClient = null
        _isReady.value = false
        scope.cancel()
    }

    private suspend fun queryProducts() {
        val client = billingClient ?: return
        val params = QueryProductDetailsParams.newBuilder()
            .setProductList(
                BillingProducts.ALL.map { productId ->
                    QueryProductDetailsParams.Product.newBuilder()
                        .setProductId(productId)
                        .setProductType(BillingClient.ProductType.SUBS)
                        .build()
                }
            )
            .build()
        // PBL 8: the suspend queryProductDetails returns a
        // QueryProductDetailsResult — fetched products in
        // productDetailsList (still nullable in the 8.0.0 ktx
        // wrapper) and any that Play could not fetch in
        // unfetchedProductList, instead of silently dropping them.
        // Unfetched products (not created in Play Console yet, wrong
        // account, ...) simply stay absent from _products, so their
        // rows keep the price-unavailable placeholder and a disabled
        // purchase button.
        val result = client.queryProductDetails(params)
        if (result.billingResult.responseCode == BillingClient.BillingResponseCode.OK) {
            _products.value = result.productDetailsList
                .orEmpty()
                .associateBy { it.productId }
        }
        // On failure _products stays as-is (empty first time): the page
        // shows the price-unavailable placeholder, never a made-up price.
    }

    /**
     * Launch the Play purchase sheet for [productId]. Returns false
     * (and emits [BillingEvent.Failed]) when the client is not ready
     * or Play has no ProductDetails / offer for the product — the UI
     * disables the button in that state, so this is a safety net.
     */
    fun launchPurchase(activity: Activity, productId: String): Boolean {
        // A6: anonymous / signed out — never launch the Play sheet.
        // Benefits bind to an email account and the backend refuses
        // anonymous verification (403 billing_registration_required),
        // so guide to registration instead of taking payment first.
        if (!isRegisteredAccount) {
            _events.tryEmit(BillingEvent.RegistrationRequired)
            return false
        }
        val client = billingClient
        val details = _products.value[productId]
        val offerToken = details?.subscriptionOfferDetails
            ?.firstOrNull()?.offerToken
        if (client == null || !client.isReady || details == null || offerToken == null) {
            _events.tryEmit(
                BillingEvent.Failed(BillingClient.BillingResponseCode.SERVICE_UNAVAILABLE)
            )
            return false
        }
        val paramsBuilder = BillingFlowParams.newBuilder()
            .setProductDetailsParamsList(
                listOf(
                    BillingFlowParams.ProductDetailsParams.newBuilder()
                        .setProductDetails(details)
                        .setOfferToken(offerToken)
                        .build()
                )
            )
        obfuscatedAccountId?.let { paramsBuilder.setObfuscatedAccountId(it) }
        val result = client.launchBillingFlow(activity, paramsBuilder.build())
        return when (result.responseCode) {
            BillingClient.BillingResponseCode.OK -> true
            BillingClient.BillingResponseCode.ITEM_ALREADY_OWNED -> {
                _events.tryEmit(BillingEvent.AlreadyOwned)
                scope.launch { verifyOwnedPurchases(announce = true) }
                false
            }
            else -> {
                _events.tryEmit(BillingEvent.Failed(result.responseCode))
                false
            }
        }
    }

    /**
     * "Restore purchase": re-query owned subscriptions and re-verify
     * each token with the backend. Returns the entitlement the backend
     * confirmed, or null when Play owns nothing / verification failed
     * (the outcome is also emitted on [events] when [announce]).
     */
    suspend fun restorePurchases(): EntitlementDto? {
        // A6: restoring verifies tokens against the signed-in account;
        // anonymously there is no account to bind to. Register first.
        if (!isRegisteredAccount) {
            _events.tryEmit(BillingEvent.RegistrationRequired)
            return null
        }
        if (billingClient?.isReady != true) {
            start()
            return null
        }
        return verifyOwnedPurchases(announce = true)
    }

    /** Refresh the entitlement straight from the backend. */
    suspend fun refreshEntitlement(): EntitlementDto? {
        val result = repository.getEntitlement()
        result.onSuccess { _entitlement.value = it }
        return result.getOrNull()
    }

    override fun onPurchasesUpdated(result: BillingResult, purchases: List<Purchase>?) {
        when (result.responseCode) {
            BillingClient.BillingResponseCode.OK -> {
                val list = purchases.orEmpty()
                if (list.isEmpty()) {
                    _events.tryEmit(BillingEvent.Failed(result.responseCode))
                    return
                }
                list.forEach { purchase -> handlePurchase(purchase, announce = true) }
            }
            BillingClient.BillingResponseCode.USER_CANCELED ->
                _events.tryEmit(BillingEvent.Cancelled)
            BillingClient.BillingResponseCode.ITEM_ALREADY_OWNED -> {
                _events.tryEmit(BillingEvent.AlreadyOwned)
                scope.launch { verifyOwnedPurchases(announce = true) }
            }
            else -> _events.tryEmit(BillingEvent.Failed(result.responseCode))
        }
    }

    /**
     * One purchase from Play: PURCHASED -> verify token with the
     * backend, then acknowledge; PENDING -> tell the user, grant
     * nothing (Play re-delivers it as PURCHASED once paid).
     */
    private fun handlePurchase(purchase: Purchase, announce: Boolean) {
        when (purchase.purchaseState) {
            Purchase.PurchaseState.PURCHASED -> {
                val productId = purchase.products.firstOrNull() ?: return
                scope.launch {
                    val verified = verifyAndAcknowledge(productId, purchase)
                    if (announce) {
                        if (verified != null) {
                            _events.tryEmit(BillingEvent.Verified(verified))
                        } else {
                            _events.tryEmit(BillingEvent.VerifyFailed)
                        }
                    }
                }
            }
            Purchase.PurchaseState.PENDING -> {
                if (announce) _events.tryEmit(BillingEvent.Pending)
            }
            else -> Unit // UNSPECIFIED_STATE: nothing to grant or say.
        }
    }

    /** Query owned subscriptions and verify each PURCHASED one.
     * Returns the last entitlement the backend confirmed. */
    private suspend fun verifyOwnedPurchases(announce: Boolean): EntitlementDto? {
        // A6: the automatic re-verify on connect must not fire
        // anonymous verify calls (403 billing_registration_required).
        // Owned purchases stay unacknowledged with Play and are
        // re-verified once the user registers / signs in.
        if (!isRegisteredAccount) {
            if (announce) _events.tryEmit(BillingEvent.RegistrationRequired)
            return null
        }
        val client = billingClient ?: return null
        if (!client.isReady) return null
        val params = QueryPurchasesParams.newBuilder()
            .setProductType(BillingClient.ProductType.SUBS)
            .build()
        val result = client.queryPurchasesAsync(params)
        if (result.billingResult.responseCode != BillingClient.BillingResponseCode.OK) {
            if (announce) {
                _events.tryEmit(BillingEvent.Failed(result.billingResult.responseCode))
            }
            return null
        }
        var last: EntitlementDto? = null
        for (purchase in result.purchasesList) {
            when (purchase.purchaseState) {
                Purchase.PurchaseState.PURCHASED -> {
                    val productId = purchase.products.firstOrNull() ?: continue
                    verifyAndAcknowledge(productId, purchase)?.let { last = it }
                }
                Purchase.PurchaseState.PENDING -> {
                    if (announce) _events.tryEmit(BillingEvent.Pending)
                }
                else -> Unit
            }
        }
        if (announce && last != null) {
            _events.tryEmit(BillingEvent.Verified(last))
        }
        return last
    }

    /**
     * Report the token to the backend; acknowledge with Play only
     * after the backend confirms. If verification fails the purchase
     * stays unacknowledged on purpose: Play keeps delivering it, so
     * the next start / restore retries the same token instead of the
     * user paying for an entitlement the server never recorded.
     */
    private suspend fun verifyAndAcknowledge(
        productId: String,
        purchase: Purchase
    ): EntitlementDto? {
        // A6, last line of defence: never send a token for anonymous
        // verification, whatever path delivered the purchase.
        if (!isRegisteredAccount) return null
        val result = repository.verifyGooglePurchase(productId, purchase.purchaseToken)
        val entitlement = result.getOrNull() ?: return null
        _entitlement.value = entitlement
        if (!purchase.isAcknowledged) {
            val client = billingClient
            if (client != null && client.isReady) {
                val ackParams = AcknowledgePurchaseParams.newBuilder()
                    .setPurchaseToken(purchase.purchaseToken)
                    .build()
                // Acknowledgement failure is not fatal: Play re-delivers
                // the purchase and the next verify retries the ack.
                runCatching { client.acknowledgePurchase(ackParams) }
            }
        }
        return entitlement
    }

    companion object {
        private const val MAX_RECONNECT_ATTEMPTS = 3
        private const val RECONNECT_DELAY_MS = 2_000L
    }
}

/**
 * The price to show for a subscription product: Play's own formatted
 * price for the recurring phase (the last pricing phase, so a trial /
 * intro phase never masquerades as the regular price). Null when
 * Play returned no offer — the UI then shows a placeholder and
 * disables purchase; a price is never hard-coded.
 */
fun ProductDetails.formattedPrice(): String? {
    val offer = subscriptionOfferDetails?.firstOrNull() ?: return null
    val phases = offer.pricingPhases.pricingPhaseList
    return phases.lastOrNull()?.formattedPrice?.takeIf { it.isNotBlank() }
}
