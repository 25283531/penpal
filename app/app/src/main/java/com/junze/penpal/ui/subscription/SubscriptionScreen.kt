package com.junze.penpal.ui.subscription

import android.app.Activity
import android.content.Context
import android.content.ContextWrapper
import android.content.Intent
import android.net.Uri
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.junze.penpal.R
import com.junze.penpal.data.billing.BillingEvent
import com.junze.penpal.data.billing.BillingGate
import com.junze.penpal.data.billing.BillingManager
import com.junze.penpal.data.billing.BillingProducts
import com.junze.penpal.data.billing.formattedPrice
import com.junze.penpal.ui.components.Notice
import com.junze.penpal.ui.components.PaperCard
import com.junze.penpal.ui.components.PostmarkLabel
import com.junze.penpal.ui.components.formatDateTimeShanghai
import com.junze.penpal.ui.theme.PenpalSpacing
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch

class SubscriptionViewModel(
    private val billingManager: BillingManager
) : ViewModel() {

    val products = billingManager.products
    val isBillingReady = billingManager.isReady
    val entitlement = billingManager.entitlement

    private val _notice = MutableStateFlow<Notice?>(null)
    val notice: StateFlow<Notice?> = _notice

    private val _restoring = MutableStateFlow(false)
    val restoring: StateFlow<Boolean> = _restoring

    init {
        // Connect + load Play prices, and show the backend's current
        // entitlement (never a locally guessed tier).
        billingManager.start()
        viewModelScope.launch { billingManager.refreshEntitlement() }
        viewModelScope.launch {
            billingManager.events.collect { event ->
                _notice.value = Notice(
                    when (event) {
                        is BillingEvent.Verified -> R.string.sub_purchase_success
                        BillingEvent.Pending -> R.string.sub_purchase_pending
                        BillingEvent.Cancelled -> R.string.sub_purchase_cancelled
                        BillingEvent.AlreadyOwned -> R.string.sub_purchase_already_owned
                        is BillingEvent.Failed -> R.string.sub_purchase_failed
                        BillingEvent.VerifyFailed -> R.string.sub_verify_failed
                        BillingEvent.RegistrationRequired -> R.string.sub_register_first
                    }
                )
            }
        }
    }

    fun subscribe(activity: Activity, productId: String) {
        billingManager.launchPurchase(activity, productId)
    }

    fun restore() {
        viewModelScope.launch {
            _restoring.value = true
            val restored = billingManager.restorePurchases()
            _restoring.value = false
            if (restored == null) {
                // Nothing owned, or verification failed: say so plainly
                // instead of leaving the tap unanswered. (A successful
                // restore already announced itself via BillingEvent.)
                if (_notice.value == null) {
                    _notice.value = Notice(R.string.sub_restore_none)
                }
            }
        }
    }

    fun clearNotice() {
        _notice.value = null
    }
}

/** Localised tier name for an entitlement / membership plan string. */
@Composable
fun planName(plan: String?): String = stringResource(
    when (plan) {
        "member" -> R.string.sub_plan_member
        "premium" -> R.string.sub_plan_premium
        else -> R.string.sub_plan_free
    }
)

private fun Context.findActivity(): Activity? {
    var context: Context? = this
    while (context is ContextWrapper) {
        if (context is Activity) return context
        context = context.baseContext
    }
    return null
}

/**
 * Subscription page: two tiers (member = daily replies; premium =
 * 12h first reply + archive all open + 3 letters a day + expedite 2/month), monthly / yearly
 * each. Prices come only from Play ProductDetails formatted price —
 * when Play returns nothing (products not created yet, no Play
 * account, sideloaded build) the row shows a placeholder and the
 * subscribe button is disabled. No price is hard-coded.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SubscriptionScreen(
    viewModel: SubscriptionViewModel,
    onBack: () -> Unit,
    onPrivacyClick: () -> Unit,
    /** False = anonymous browsing: benefits bind to an email account,
     * so the purchase entries stay shut behind a register prompt. */
    isRegistered: Boolean = true,
    onRegisterClick: () -> Unit = {}
) {
    val products by viewModel.products.collectAsState()
    val isBillingReady by viewModel.isBillingReady.collectAsState()
    val entitlement by viewModel.entitlement.collectAsState()
    val notice by viewModel.notice.collectAsState()
    val restoring by viewModel.restoring.collectAsState()
    val context = LocalContext.current

    val snackbarHostState = remember { SnackbarHostState() }
    val noticeText = notice?.let { stringResource(it.resId, *it.args.toTypedArray()) }
    LaunchedEffect(noticeText) {
        noticeText?.let {
            snackbarHostState.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    // A6: a subscribe tap from an anonymous / signed-out user goes
    // to registration, never to the Play sheet. BillingManager
    // re-checks the same gate before launchBillingFlow, so this
    // routing is guidance, not the only line of defence.
    val onSubscribeTap: (String) -> Unit = { productId ->
        when (BillingGate.purchaseAction(isRegistered)) {
            BillingGate.PurchaseAction.REGISTER_FIRST -> onRegisterClick()
            BillingGate.PurchaseAction.LAUNCH_PURCHASE ->
                context.findActivity()?.let { activity ->
                    viewModel.subscribe(activity, productId)
                }
        }
    }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            TopAppBar(
                title = { Text(text = stringResource(R.string.sub_title)) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = stringResource(R.string.action_back)
                        )
                    }
                }
            )
        }
    ) { padding ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .padding(horizontal = PenpalSpacing.page),
            verticalArrangement = Arrangement.spacedBy(PenpalSpacing.item)
        ) {
            item { Spacer(modifier = Modifier.height(PenpalSpacing.tight)) }
            item {
                Text(
                    text = stringResource(R.string.sub_intro),
                    style = MaterialTheme.typography.headlineSmall
                )
            }

            // ---- Current tier, from the backend entitlement ----
            item {
                PaperCard(
                    modifier = Modifier.fillMaxWidth(),
                    containerColor = MaterialTheme.colorScheme.primaryContainer
                ) {
                    Column(modifier = Modifier.padding(PenpalSpacing.card)) {
                        Text(
                            text = stringResource(R.string.sub_current_plan),
                            style = MaterialTheme.typography.labelLarge,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        Spacer(modifier = Modifier.height(4.dp))
                        Text(
                            text = planName(entitlement?.plan),
                            style = MaterialTheme.typography.titleLarge
                        )
                        entitlement?.expiresAt?.takeIf { it.isNotBlank() }?.let { expiresAt ->
                            Spacer(modifier = Modifier.height(4.dp))
                            Text(
                                text = stringResource(
                                    R.string.sub_expires_at,
                                    formatDateTimeShanghai(expiresAt)
                                ),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                    }
                }
            }

            // C5: an existing paid subscription makes every tier /
            // period mutually exclusive on this page (all purchase
            // entries disabled in TierCard); point the user at the
            // store's subscription management for changes/cancel.
            if (entitlement?.isPaid == true) {
                item {
                    Text(
                        text = stringResource(R.string.sub_manage_in_store),
                        style = MaterialTheme.typography.bodyLarge,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }

            if (!isRegistered) {
                item {
                    Column(verticalArrangement = Arrangement.spacedBy(PenpalSpacing.tight)) {
                        Text(
                            text = stringResource(R.string.sub_register_first),
                            style = MaterialTheme.typography.bodyLarge,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                        Button(
                            onClick = onRegisterClick,
                            modifier = Modifier.fillMaxWidth().height(48.dp)
                        ) {
                            Text(text = stringResource(R.string.account_login_register))
                        }
                    }
                }
            }

            if (!isBillingReady && products.isEmpty()) {
                item {
                    Text(
                        text = stringResource(R.string.sub_billing_unavailable),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }

            // ---- Member: daily replies ----
            item {
                TierCard(
                    titleRes = R.string.sub_plan_member,
                    benefitsRes = R.string.sub_member_benefits,
                    monthlyProductId = BillingProducts.MEMBER_MONTHLY,
                    yearlyProductId = BillingProducts.MEMBER_YEARLY,
                    monthlyPrice = products[BillingProducts.MEMBER_MONTHLY]?.formattedPrice(),
                    yearlyPrice = products[BillingProducts.MEMBER_YEARLY]?.formattedPrice(),
                    currentProductId = entitlement?.takeIf { it.isPaid }?.productId,
                    hasPaidSubscription = entitlement?.isPaid == true,
                    isRegistered = isRegistered,
                    onSubscribe = onSubscribeTap
                )
            }

            // ---- Premium: 12h first reply + archive all open + 3 letters/day + expedite 2/month ----
            item {
                TierCard(
                    titleRes = R.string.sub_plan_premium,
                    benefitsRes = R.string.sub_premium_benefits,
                    monthlyProductId = BillingProducts.PREMIUM_MONTHLY,
                    yearlyProductId = BillingProducts.PREMIUM_YEARLY,
                    monthlyPrice = products[BillingProducts.PREMIUM_MONTHLY]?.formattedPrice(),
                    yearlyPrice = products[BillingProducts.PREMIUM_YEARLY]?.formattedPrice(),
                    currentProductId = entitlement?.takeIf { it.isPaid }?.productId,
                    hasPaidSubscription = entitlement?.isPaid == true,
                    isRegistered = isRegistered,
                    onSubscribe = onSubscribeTap
                )
            }

            // ---- Restore + auto-renew terms ----
            item {
                OutlinedButton(
                    // A6: restore binds to the signed-in account, so
                    // an anonymous tap guides to registration too.
                    onClick = {
                        when (BillingGate.purchaseAction(isRegistered)) {
                            BillingGate.PurchaseAction.REGISTER_FIRST ->
                                onRegisterClick()
                            BillingGate.PurchaseAction.LAUNCH_PURCHASE ->
                                viewModel.restore()
                        }
                    },
                    enabled = !restoring,
                    modifier = Modifier.fillMaxWidth().height(48.dp)
                ) {
                    if (restoring) {
                        CircularProgressIndicator(
                            modifier = Modifier.padding(end = 8.dp),
                            strokeWidth = 2.dp
                        )
                        Text(text = stringResource(R.string.sub_restoring))
                    } else {
                        Text(text = stringResource(R.string.sub_restore))
                    }
                }
            }
            item {
                Text(
                    text = stringResource(R.string.sub_auto_renew),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
            item {
                HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.Center,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    TextButton(onClick = {
                        // Google Play terms govern the subscription itself.
                        runCatching {
                            context.startActivity(
                                Intent(
                                    Intent.ACTION_VIEW,
                                    Uri.parse(
                                        "https://play.google.com/intl/en_us/about/play-terms/"
                                    )
                                )
                            )
                        }
                    }) {
                        Text(text = stringResource(R.string.sub_terms))
                    }
                    Text(
                        text = "·",
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    TextButton(onClick = onPrivacyClick) {
                        Text(text = stringResource(R.string.sub_privacy))
                    }
                }
            }
            item { Spacer(modifier = Modifier.height(PenpalSpacing.section)) }
        }
    }
}

@Composable
private fun TierCard(
    titleRes: Int,
    benefitsRes: Int,
    monthlyProductId: String,
    yearlyProductId: String,
    monthlyPrice: String?,
    yearlyPrice: String?,
    currentProductId: String?,
    hasPaidSubscription: Boolean,
    isRegistered: Boolean,
    onSubscribe: (String) -> Unit
) {
    PaperCard(modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(PenpalSpacing.card)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = stringResource(titleRes),
                    style = MaterialTheme.typography.titleLarge
                )
                if (currentProductId == monthlyProductId ||
                    currentProductId == yearlyProductId
                ) {
                    PostmarkLabel(text = stringResource(R.string.sub_current_badge))
                }
            }
            Spacer(modifier = Modifier.height(PenpalSpacing.tight))
            Text(
                text = stringResource(benefitsRes),
                style = MaterialTheme.typography.bodyLarge,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            Spacer(modifier = Modifier.height(PenpalSpacing.item))
            PriceRow(
                periodRes = R.string.sub_period_monthly,
                priceText = monthlyPrice?.let {
                    stringResource(R.string.sub_price_per_month, it)
                },
                isCurrent = currentProductId == monthlyProductId,
                hasPaidSubscription = hasPaidSubscription,
                isRegistered = isRegistered,
                onSubscribe = { onSubscribe(monthlyProductId) }
            )
            Spacer(modifier = Modifier.height(PenpalSpacing.tight))
            PriceRow(
                periodRes = R.string.sub_period_yearly,
                priceText = yearlyPrice?.let {
                    stringResource(R.string.sub_price_per_year, it)
                },
                isCurrent = currentProductId == yearlyProductId,
                hasPaidSubscription = hasPaidSubscription,
                isRegistered = isRegistered,
                onSubscribe = { onSubscribe(yearlyProductId) }
            )
        }
    }
}

@Composable
private fun PriceRow(
    periodRes: Int,
    /** Play's formatted price, or null when Play returned none. */
    priceText: String?,
    isCurrent: Boolean,
    hasPaidSubscription: Boolean,
    isRegistered: Boolean,
    onSubscribe: () -> Unit
) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically
    ) {
        Column(modifier = Modifier.weight(1f)) {
            Text(
                text = stringResource(periodRes),
                style = MaterialTheme.typography.labelLarge,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            Text(
                text = priceText ?: stringResource(R.string.sub_price_unavailable),
                style = MaterialTheme.typography.titleMedium,
                color = if (priceText != null) {
                    MaterialTheme.colorScheme.onSurface
                } else {
                    MaterialTheme.colorScheme.onSurfaceVariant
                }
            )
        }
        Button(
            onClick = onSubscribe,
            // C5 + A6, decided by the pure gate: an existing paid
            // subscription disables every entry (tier/period are
            // mutually exclusive; changes go via the store), the
            // current product stays disabled, a registered user
            // needs a real Play price, and an anonymous tap stays
            // live only to guide to registration.
            enabled = BillingGate.isSubscribeButtonEnabled(
                hasPaidSubscription = hasPaidSubscription,
                isCurrentProduct = isCurrent,
                isRegistered = isRegistered,
                hasPrice = priceText != null
            )
        ) {
            Text(
                text = stringResource(
                    if (isCurrent) R.string.sub_current_badge else R.string.sub_subscribe
                )
            )
        }
    }
}
