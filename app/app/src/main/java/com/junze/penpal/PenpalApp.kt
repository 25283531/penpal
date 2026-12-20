package com.junze.penpal

import android.app.Application
import coil.ImageLoader
import coil.ImageLoaderFactory
import com.junze.penpal.data.api.ApiClient
import com.junze.penpal.data.billing.BillingManager
import com.junze.penpal.data.api.CertificatePins
import com.junze.penpal.data.local.AppDatabase
import com.junze.penpal.data.prefs.SettingsStore
import com.junze.penpal.data.repository.PenpalRepository
import com.junze.penpal.ui.components.LocaleHelper
import com.junze.penpal.worker.ReminderWorker
import kotlinx.coroutines.runBlocking

/**
 * Manual DI container — no DI framework, everything is wired here and
 * passed to screens from MainActivity.
 *
 * The backend address is built into the app (ApiClient.DEFAULT_BASE_URL)
 * — the user cannot change it.
 *
 * Image loading goes through the pinned client too (ImageLoaderFactory):
 * Coil's default client would use plain system-CA trust, so character
 * photos are fetched with the same certificate pins as the API.
 */
class PenpalApp : Application(), ImageLoaderFactory {

    lateinit var settings: SettingsStore
        private set
    lateinit var apiClient: ApiClient
        private set
    lateinit var repository: PenpalRepository
        private set

    /** Google Play Billing client wrapper (process lifetime). Created
     * here, connected from MainActivity so owned / pending purchases
     * are re-verified promptly on launch. */
    lateinit var billingManager: BillingManager
        private set

    /** Coil image loading (character photos) over the pinned client. */
    override fun newImageLoader(): ImageLoader = ImageLoader.Builder(this)
        .okHttpClient { CertificatePins.pinnedClientBuilder().build() }
        .build()

    override fun onCreate() {
        super.onCreate()
        settings = SettingsStore(this)
        // One-time token migration (0.2.2, audit H5): move a plaintext
        // DataStore token into encrypted storage and delete the old
        // value. runBlocking on purpose — this is a local file read,
        // milliseconds, and no repository call may see the pre-migration
        // state. After this returns, SettingsStore.token is the only
        // token source.
        runBlocking { settings.migrateLegacyToken() }
        // Apply the stored language before anything reads Locale.getDefault()
        // (TimeFormat, displayGender). Activity resources are wrapped
        // separately in MainActivity.attachBaseContext.
        LocaleHelper.apply(LocaleHelper.readStoredLanguage(this))
        apiClient = ApiClient()
        repository = PenpalRepository(
            apiClient = apiClient,
            settings = settings,
            db = AppDatabase.get(this)
        )
        billingManager = BillingManager(this, repository, settings)

        // Daily local reminders at 8:00 and 20:00.
        ReminderWorker.schedule(this)
    }
}
