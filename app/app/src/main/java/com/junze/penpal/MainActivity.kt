package com.junze.penpal

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Email
import androidx.compose.material.icons.filled.Face
import androidx.compose.material.icons.filled.Person
import androidx.compose.material3.Badge
import androidx.compose.material3.BadgedBox
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.core.content.ContextCompat
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.navigation.NavController
import androidx.navigation.NavDestination.Companion.hierarchy
import androidx.navigation.NavGraph.Companion.findStartDestination
import androidx.navigation.NavType
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.compose.rememberNavController
import androidx.navigation.navArgument
import com.junze.penpal.data.update.ApkInstaller
import com.junze.penpal.ui.account.AccountScreen
import com.junze.penpal.ui.account.AccountViewModel
import com.junze.penpal.ui.home.HomeScreen
import com.junze.penpal.ui.home.HomeViewModel
import com.junze.penpal.ui.home.UnreadViewModel
import com.junze.penpal.ui.letters.CharacterDetailScreen
import com.junze.penpal.ui.letters.CharactersScreen
import com.junze.penpal.ui.letters.CharactersViewModel
import com.junze.penpal.ui.letters.LetterDetailScreen
import com.junze.penpal.ui.letters.LetterDetailViewModel
import com.junze.penpal.ui.letters.WriteLetterScreen
import com.junze.penpal.ui.letters.WriteLetterViewModel
import com.junze.penpal.ui.components.LocaleHelper
import com.junze.penpal.ui.me.MeScreen
import com.junze.penpal.ui.memory.MemoryScreen
import com.junze.penpal.ui.memory.MemoryViewModel
import com.junze.penpal.ui.me.MeViewModel
import com.junze.penpal.ui.update.AppUpdateViewModel
import com.junze.penpal.ui.update.UpdateDialog
import com.junze.penpal.ui.update.UpdateDownloadDialog
import com.junze.penpal.ui.update.UpdateUiState
import com.junze.penpal.ui.privacy.PrivacyScreen
import com.junze.penpal.ui.subscription.SubscriptionScreen
import com.junze.penpal.ui.subscription.SubscriptionViewModel
import com.junze.penpal.ui.privacy.PrivacyViewModel
import com.junze.penpal.ui.components.Notice
import com.junze.penpal.ui.nav.Routes
import com.junze.penpal.ui.theme.LocalCharacterFontsEnabled
import com.junze.penpal.ui.theme.PenpalTheme
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.launch

class MainActivity : ComponentActivity() {

    private val notificationPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { /* best effort */ }

    /**
     * Resources for this Activity resolve in the stored app language
     * (Chinese default). The language is read synchronously here because
     * no coroutine scope exists yet in attachBaseContext.
     */
    override fun attachBaseContext(newBase: Context) {
        super.attachBaseContext(
            LocaleHelper.wrap(newBase, LocaleHelper.readStoredLanguage(newBase))
        )
    }

    /**
     * Language switch from the "我" page: persist, apply to
     * Locale.getDefault(), then recreate this Activity (not the app) so
     * the new resources load immediately. The recreated Activity reads
     * the saved language back in attachBaseContext.
     */
    fun setAppLanguage(code: String) {
        lifecycleScope.launch {
            (application as PenpalApp).settings.saveLanguage(code)
            LocaleHelper.apply(code)
            recreate()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // No screenshots / screen recordings / recent-tasks thumbnails
        // of any screen in this app (audit low-risk): letters, the
        // write page and the account page all live under this Activity.
        window.setFlags(
            WindowManager.LayoutParams.FLAG_SECURE,
            WindowManager.LayoutParams.FLAG_SECURE
        )
        requestNotificationPermissionIfNeeded()
        setContent {
            PenpalTheme {
                MainScaffold(
                    app = application as PenpalApp,
                    onLanguageChange = { code -> setAppLanguage(code) }
                )
            }
        }
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this, Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }
}

private data class Tab(
    val route: String,
    val labelRes: Int,
    val icon: ImageVector
)

// P0: 首页 -> 信箱/Letters (the page is nothing but letters), with an
// envelope icon; Pen Pals and Me keep their names.
private val TABS = listOf(
    Tab(Routes.HOME, R.string.nav_home, Icons.Filled.Email),
    Tab(Routes.CHARACTERS, R.string.nav_letters, Icons.Filled.Face),
    Tab(Routes.ME, R.string.nav_me, Icons.Filled.Person)
)

/** Generic factory for ViewModels wired by hand (no DI framework). */
inline fun <reified T : ViewModel> vmFactory(crossinline create: () -> T) =
    object : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T2 : ViewModel> create(modelClass: Class<T2>): T2 = create() as T2
    }

/**
 * Bottom-tab navigation, shared by the bottom bar and by screens that
 * jump to a tab (AccountScreen's "go write / go home" exits, and the
 * login-success jump home). Internal (not private) so the navigation
 * unit test (GoTabTest) exercises this exact function instead of a
 * copy: any drift between the tested logic and the shipped logic
 * would make the test worthless.
 *
 * Behaviour: pop everything above the start destination (saving state)
 * and navigate single-top to the tab. In particular, tapping "我"
 * while on the account page (change password / verify email) must pop
 * the account page off the stack: the back stack afterwards is
 * [home, me], so neither tapping the tab nor pressing system-back
 * from "我" can land the user back on the change-password page.
 *
 * Deliberately NO restoreState: with restoreState = true, tapping a
 * tab whose destination is already on the back stack below the top
 * (e.g. [home, me, account] -> "我") is a complete no-op in
 * navigation 2.8.0 — NavController attempts a state restore for the
 * target, finds no saved state for it (it was never popped), and
 * returns without popping or navigating, leaving the user stuck on
 * the account page. Reproduced at runtime by GoTabTest (CI run
 * 45622214667: goTab left the stack exactly [graph, home, me,
 * account]; the same shapes pass with restoreState dropped).
 * Cost of dropping it: a tab switch no longer restores that tab's
 * previously saved UI state (e.g. scroll position); the tab is
 * rebuilt fresh instead. For this app that is negligible — Home
 * refreshes on every return, lists come from cache — and it is the
 * only change that makes tab taps work in every stack shape.
 */
internal fun navigateToTab(navController: NavController, route: String) {
    navController.navigate(route) {
        popUpTo(navController.graph.findStartDestination().id) {
            saveState = true
        }
        launchSingleTop = true
    }
}

/**
 * Where "寄出" lands, from the back-stack routes (oldest first, WRITE
 * on top). From a letter detail the write screen pops twice (write ->
 * detail -> the screen under the detail); otherwise once. Returns the
 * landing route, or null when the stack is too short to tell (the
 * caller then pops once and shows no notice).
 *
 * Pure so the pop counts are unit-testable without a NavController:
 * [HOME, LETTER_DETAIL, WRITE] + from-detail -> HOME (the reported
 * bug's path); [.., CHARACTER_DETAIL, WRITE] -> CHARACTER_DETAIL
 * (single pop, never back onto the letter detail); [..,
 * CHARACTER_DETAIL, LETTER_DETAIL, WRITE] + from-detail ->
 * CHARACTER_DETAIL (double pop lands on the thread, not Home).
 */
fun sendReturnLandingRoute(
    stackRoutes: List<String?>,
    cameFromLetterDetail: Boolean
): String? {
    val pops = if (cameFromLetterDetail) 2 else 1
    return stackRoutes.getOrNull(stackRoutes.size - 1 - pops)
}

@Composable
private fun MainScaffold(app: PenpalApp, onLanguageChange: (String) -> Unit) {
    val navController = rememberNavController()
    val navBackStackEntry by navController.currentBackStackEntryAsState()
    val currentDestination = navBackStackEntry?.destination

    // One unread-count source for the Home badge + the screens. Refreshes
    // on every navigation change (cheap GET; silent on failure) so the
    // badge is never a locally guessed number.
    val unreadViewModel: UnreadViewModel = viewModel(
        factory = vmFactory { UnreadViewModel(app, app.repository) }
    )
    val unreadCount by unreadViewModel.unreadCount.collectAsState()

    // Home's ViewModel lives at the scaffold level (not inside the HOME
    // route) so returning to HOME can trigger a timeline refresh — e.g.
    // after a failed send, the outstanding letter the server already
    // holds must appear as soon as the user comes back.
    val homeViewModel: HomeViewModel = viewModel(
        factory = vmFactory { HomeViewModel(app.repository, app.settings) }
    )

    // App update: one shared ViewModel for the whole scaffold — the
    // auto check fires on entering Home, the manual check lives on
    // the Me page, and the dialogs overlay whichever tab is open.
    val updateViewModel: AppUpdateViewModel = viewModel(
        factory = vmFactory { AppUpdateViewModel(app, app.settings) }
    )
    val updateState by updateViewModel.state.collectAsState()
    val appLanguage by app.settings.language.collectAsState(initial = "zh")
    val context = LocalContext.current

    // Unknown-sources round-trip: when the user has not allowed this
    // app to install APKs yet, they are sent to Settings; on return
    // the pending APK install is retried (or they get one message).
    val unknownSourcesLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) {
        val pending = updateViewModel.pendingInstallFile ?: return@rememberLauncherForActivityResult
        if (ApkInstaller.canInstallUnknownSources(context)) {
            runCatching {
                context.startActivity(ApkInstaller.installIntent(context, pending))
            }.onFailure { updateViewModel.reportInstallFailed() }
        } else {
            updateViewModel.clearPendingInstall()
        }
    }

    fun tryInstall(file: java.io.File) {
        if (ApkInstaller.canInstallUnknownSources(context)) {
            runCatching {
                context.startActivity(ApkInstaller.installIntent(context, file))
            }.onFailure { updateViewModel.reportInstallFailed() }
            updateViewModel.markInstallStarted(file)
        } else {
            updateViewModel.markInstallStarted(file)
            unknownSourcesLauncher.launch(
                ApkInstaller.unknownSourcesSettingsIntent(context)
            )
        }
    }

    // A verified download hands the APK to the installer exactly once.
    LaunchedEffect(updateState) {
        val ready = updateState as? UpdateUiState.ReadyToInstall ?: return@LaunchedEffect
        tryInstall(ready.file)
    }

    // Whether an email account is registered: gates all write entries
    // (anonymous browsing is read-only). Null = not loaded yet.
    val registeredEmail by app.settings.accountEmail.collectAsState(initial = null)
    val isRegistered = registeredEmail != null

    // Play Billing: connect once per process so owned / pending
    // purchases are re-verified with the backend promptly. Idempotent
    // inside BillingManager; a device without Play just stays unready
    // and the subscription page shows prices as unavailable.
    LaunchedEffect(Unit) {
        app.billingManager.start()
    }

    LaunchedEffect(navBackStackEntry) {
        unreadViewModel.refresh()
        if (navBackStackEntry?.destination?.route == Routes.HOME) {
            homeViewModel.refresh()
            // Auto update check: at most one popup a day (gated inside
            // the ViewModel); silent on every failure.
            updateViewModel.checkAuto()
        }
    }

    val goTab: (String) -> Unit = { route -> navigateToTab(navController, route) }
    val characterFontsEnabled by app.settings.characterFontsEnabled
        .collectAsState(initial = true)

    CompositionLocalProvider(
        LocalCharacterFontsEnabled provides characterFontsEnabled
    ) {
    Scaffold(
        containerColor = MaterialTheme.colorScheme.background,
        bottomBar = {
            // Restrained tab bar: paper ground, hairline top edge via
            // tonal separation only, cinnabar reserved for the
            // selected tab's icon/label and a pale seal-wax indicator.
            NavigationBar(
                containerColor = MaterialTheme.colorScheme.surface,
                tonalElevation = 0.dp
            ) {
                TABS.forEach { tab ->
                    val selected = currentDestination?.hierarchy?.any { it.route == tab.route } == true
                    NavigationBarItem(
                        selected = selected,
                        onClick = { goTab(tab.route) },
                        colors = NavigationBarItemDefaults.colors(
                            selectedIconColor = MaterialTheme.colorScheme.primary,
                            selectedTextColor = MaterialTheme.colorScheme.primary,
                            indicatorColor = MaterialTheme.colorScheme.primaryContainer,
                            unselectedIconColor = MaterialTheme.colorScheme.onSurfaceVariant,
                            unselectedTextColor = MaterialTheme.colorScheme.onSurfaceVariant
                        ),
                        icon = {
                            if (tab.route == Routes.HOME && unreadCount > 0) {
                                BadgedBox(
                                    badge = { Badge { Text(text = unreadCount.toString()) } }
                                ) {
                                    Icon(tab.icon, contentDescription = null)
                                }
                            } else {
                                Icon(tab.icon, contentDescription = null)
                            }
                        },
                        label = { Text(text = stringResource(tab.labelRes)) }
                    )
                }
            }
        }
    ) { innerPadding ->
        NavHost(
            navController = navController,
            startDestination = Routes.HOME,
            modifier = Modifier.padding(innerPadding)
        ) {
            composable(Routes.HOME) {
                HomeScreen(
                    viewModel = homeViewModel,
                    onLetterClick = { id ->
                        navController.navigate(Routes.letterDetail(id))
                    },
                    onVerifyClick = { navController.navigate(Routes.ACCOUNT) },
                    onRefreshUnread = { unreadViewModel.refresh() },
                    onLoginClick = { navController.navigate(Routes.ACCOUNT) },
                    onGoPenPals = { goTab(Routes.CHARACTERS) }
                )
            }
            composable(Routes.CHARACTERS) {
                val vm: CharactersViewModel = viewModel(
                    factory = vmFactory { CharactersViewModel(app.repository, app.settings) }
                )
                CharactersScreen(
                    viewModel = vm,
                    onCharacterClick = { id ->
                        navController.navigate(Routes.characterDetail(id))
                    },
                    onLoginClick = { navController.navigate(Routes.ACCOUNT) }
                )
            }
            composable(
                route = Routes.CHARACTER_DETAIL,
                arguments = listOf(navArgument("characterId") { type = NavType.StringType })
            ) { backStackEntry ->
                val characterId = backStackEntry.arguments?.getString("characterId")
                    ?: return@composable
                val vm: CharactersViewModel = viewModel(
                    factory = vmFactory { CharactersViewModel(app.repository, app.settings) }
                )
                CharacterDetailScreen(
                    characterId = characterId,
                    viewModel = vm,
                    onWriteClick = { navController.navigate(Routes.writeLetter(characterId)) },
                    onLetterClick = { id ->
                        navController.navigate(Routes.letterDetail(id))
                    },
                    onBack = { navController.popBackStack() },
                    isRegistered = isRegistered,
                    onRegisterClick = { navController.navigate(Routes.ACCOUNT) }
                )
            }
            composable(
                route = Routes.WRITE_LETTER,
                arguments = listOf(navArgument("characterId") { type = NavType.StringType })
            ) { backStackEntry ->
                val characterId = backStackEntry.arguments?.getString("characterId")
                    ?: return@composable
                val vm: WriteLetterViewModel = viewModel(
                    factory = vmFactory { WriteLetterViewModel(app.repository, app.settings) }
                )
                WriteLetterScreen(
                    characterId = characterId,
                    viewModel = vm,
                    onSent = {
                        // Back to the timeline, where the new letter (with
                        // its expected reply time) is visible. The landing
                        // screen is computed from the stack BEFORE popping
                        // (see sendReturnLandingRoute): from a letter
                        // detail page pop twice — write -> letter detail
                        // -> the timeline under it (Home, or the
                        // character thread when the detail was opened
                        // from there); from the character page one pop
                        // lands on the thread. The "sent" notice goes to
                        // whichever screen the user lands on, through
                        // that screen's own snackbar channel.
                        // The previous-entry check reads the live stack at
                        // call time, so it holds identically whether
                        // onSent fires from the auto-return effect or
                        // from a tap: no navigation happens between the
                        // send landing and the call, so the stack is the
                        // same in both cases.
                        val stackRoutes = navController.currentBackStack.value
                            .map { it.destination?.route }
                        val cameFromLetterDetail =
                            navController.previousBackStackEntry?.destination?.route ==
                                Routes.LETTER_DETAIL
                        val landing =
                            sendReturnLandingRoute(stackRoutes, cameFromLetterDetail)
                        navController.popBackStack()
                        if (cameFromLetterDetail) navController.popBackStack()
                        when (landing) {
                            Routes.HOME -> homeViewModel.showNotice(
                                Notice(R.string.letter_sent)
                            )
                            Routes.CHARACTER_DETAIL -> {
                                // Same entry-scoped ViewModel instance the
                                // thread screen itself observes.
                                val entry = navController.getBackStackEntry(
                                    Routes.CHARACTER_DETAIL
                                )
                                ViewModelProvider(
                                    entry,
                                    vmFactory { CharactersViewModel(app.repository, app.settings) }
                                )[CharactersViewModel::class.java]
                                    .showNotice(Notice(R.string.letter_sent))
                            }
                        }
                    },
                    onBack = { navController.popBackStack() },
                    isRegistered = isRegistered,
                    onRegisterClick = { navController.navigate(Routes.ACCOUNT) }
                )
            }
            composable(
                route = Routes.LETTER_DETAIL,
                arguments = listOf(navArgument("letterId") { type = NavType.IntType })
            ) { backStackEntry ->
                val letterId = backStackEntry.arguments?.getInt("letterId")
                    ?: return@composable
                val vm: LetterDetailViewModel = viewModel(
                    factory = vmFactory { LetterDetailViewModel(app.repository, app.settings) }
                )
                LaunchedEffect(letterId) { vm.load(letterId) }
                LetterDetailScreen(
                    viewModel = vm,
                    onBack = { navController.popBackStack() },
                    onMarkedRead = { unreadViewModel.refresh() },
                    onReplyClick = { characterId ->
                        navController.navigate(Routes.writeLetter(characterId))
                    },
                    isRegistered = isRegistered,
                    onRegisterClick = { navController.navigate(Routes.ACCOUNT) }
                )
            }
            composable(Routes.ME) {
                val vm: MeViewModel = viewModel(
                    factory = vmFactory { MeViewModel(app.repository, app.settings) }
                )
                MeScreen(
                    viewModel = vm,
                    updateViewModel = updateViewModel,
                    onAccountClick = { navController.navigate(Routes.ACCOUNT) },
                    onPrivacyClick = { navController.navigate(Routes.PRIVACY) },
                    onSubscriptionClick = {
                        navController.navigate(Routes.SUBSCRIPTION)
                    },
                    onMemoryClick = { navController.navigate(Routes.MEMORY) },
                    onLanguageChange = onLanguageChange
                )
            }
            composable(Routes.MEMORY) {
                val vm: MemoryViewModel = viewModel(
                    factory = vmFactory { MemoryViewModel(app.repository) }
                )
                MemoryScreen(
                    viewModel = vm,
                    onBack = { navController.popBackStack() }
                )
            }
            composable(Routes.ACCOUNT) {
                val vm: AccountViewModel = viewModel(
                    factory = vmFactory { AccountViewModel(app.repository, app.settings) }
                )
                AccountScreen(
                    viewModel = vm,
                    onPrivacyClick = { navController.navigate(Routes.PRIVACY) },
                    onGoWrite = { goTab(Routes.CHARACTERS) },
                    onGoHome = { goTab(Routes.HOME) },
                    onBack = { navController.popBackStack() },
                    // Login success goes home (not the verify /
                    // change-password form) and the "Signed in" toast
                    // is shown on Home, where the user can see it.
                    onLoginSuccess = {
                        homeViewModel.showNotice(Notice(R.string.account_login_success))
                        goTab(Routes.HOME)
                    }
                )
            }
            composable(Routes.PRIVACY) {
                val vm: PrivacyViewModel = viewModel(
                    factory = vmFactory { PrivacyViewModel(app.repository) }
                )
                PrivacyScreen(
                    viewModel = vm,
                    onBack = { navController.popBackStack() }
                )
            }
            composable(Routes.SUBSCRIPTION) {
                val vm: SubscriptionViewModel = viewModel(
                    factory = vmFactory { SubscriptionViewModel(app.billingManager) }
                )
                SubscriptionScreen(
                    viewModel = vm,
                    onBack = { navController.popBackStack() },
                    onPrivacyClick = { navController.navigate(Routes.PRIVACY) },
                    isRegistered = isRegistered,
                    onRegisterClick = { navController.navigate(Routes.ACCOUNT) }
                )
            }
        }

        // Update dialogs overlay whichever tab is open (auto check
        // fires from Home, manual check from Me — one shared state).
        when (val state = updateState) {
            is UpdateUiState.Available -> UpdateDialog(
                info = state.info,
                language = appLanguage,
                onUpdateNow = { updateViewModel.startDownload() },
                onLater = { updateViewModel.dismissUpdate() }
            )
            is UpdateUiState.Downloading -> UpdateDownloadDialog(
                progress = state.progress,
                onCancel = { updateViewModel.cancelDownload() }
            )
            else -> Unit
        }
    }
    } // CompositionLocalProvider
}
