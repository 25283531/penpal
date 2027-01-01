import java.time.LocalDate
import java.time.ZoneId
import java.time.format.DateTimeFormatter

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.ksp)
}

android {
    namespace = "com.junze.penpal"
    // Android 16 (API 36): Play requires new apps / updates to target
    // API 36+ since 2026-08-31 (extension window ended 2026-11-01).
    // compileSdk 36 needs AGP >= 8.9.1, which needs Gradle >= 8.11.1
    // (see libs.versions.toml / gradle-wrapper.properties); Kotlin
    // 2.0.21 and the Compose BOM are unchanged. Behaviour changes to
    // re-verify on a real device: enforced edge-to-edge (opt-out
    // ignored), predictive back on by default (no onBackPressed
    // overrides in this codebase; BackHandler / Navigation handle
    // it), orientation locks ignored on >=600dp screens (none set).
    compileSdk = 36

    defaultConfig {
        applicationId = "com.junze.penpal"
        minSdk = 26
        targetSdk = 36
        // ---- Versioning rule (2026-12-03, feature/update-versioning) ----
        // versionCode = YYYYMMDDNN (int), computed from the BUILD DATE plus a
        // per-day build number NN:
        //   * YYYYMMDD = build date in Asia/Shanghai (pinned explicitly, NOT
        //     the machine's local zone: CI runners run on UTC, so LocalDate.now()
        //     without a zone could be a day behind a local Shanghai build).
        //   * NN = build number of the day, 01..99, default 01. Pass it with
        //     `-PbuildNo=N` on the Gradle command line, e.g.
        //     `gradle assembleDebug -PbuildNo=2`.
        //   * Example: first build on 2026-12-03 -> 2026120301.
        // Why date-based instead of git commit count: GitHub Actions checks out
        // a shallow clone by default (fetch-depth: 1), so `git rev-list --count`
        // is wrong in CI unless the workflow opts into a full clone; the date
        // rule behaves identically locally and in CI and needs no git history.
        // Monotonicity: strictly increasing as long as (a) no more than 99
        // builds happen in one day and (b) same-day rebuilds pass a larger
        // -PbuildNo than the previous build that day. Two builds on the same
        // day with the same (default) buildNo produce the SAME versionCode —
        // for a RELEASE build always pass an explicit, increasing -PbuildNo and
        // record it in the release notes / version.json. A rebuild on a later
        // day is always larger, whatever NN was used before.
        // Int limit: versionCode is a 32-bit signed int, max 2100000000.
        // YYYYMMDDNN stays below that until the year 2100 (2099123199), so the
        // rule is safe for this app's lifetime; the require() below fails the
        // build loudly instead of silently overflowing if that ever changes.
        // versionName is still bumped by hand per release (0.2.0 = P06–P20
        // character data + in-app update check; 0.2.1 = HTTPS switch;
        // 0.2.2 = security fixes: encrypted token/letter storage, cert
        // pinning, update verification hardening).
        val buildDate = LocalDate.now(ZoneId.of("Asia/Shanghai"))
            .format(DateTimeFormatter.BASIC_ISO_DATE) // yyyyMMdd
        val buildNo = (project.findProperty("buildNo") as String?)
            ?.toIntOrNull()?.coerceIn(1, 99) ?: 1
        val generatedVersionCode = (buildDate + buildNo.toString().padStart(2, '0')).toInt()
        require(generatedVersionCode in 1 until 2_100_000_000) {
            "Generated versionCode $generatedVersionCode is out of range (max 2100000000); " +
                "date-based YYYYMMDDNN rule no longer fits in an int"
        }
        versionCode = generatedVersionCode
        versionName = "0.2.2"

        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    // Distribution flavors (Play build compliance, audit batch A):
    //  - play:   Google Play build (AAB). No self-update code, no
    //            REQUEST_INSTALL_PACKAGES — Play policy forbids
    //            updating outside Play and restricts that permission
    //            to package-installer apps. src/play/ provides a
    //            no-op SelfUpdateHandle; nothing update-related is
    //            compiled or merged in.
    //  - direct: sideloaded APK, keeps the in-app update flow
    //            (src/direct/: data/update, ui/update, its own
    //            manifest with the install permission + FileProvider).
    // Both flavors keep the same applicationId and version rule, so
    // a direct install and a Play install are the same app.
    flavorDimensions += "distribution"
    productFlavors {
        create("play") {
            dimension = "distribution"
        }
        create("direct") {
            dimension = "distribution"
        }
    }

    // Play upload signing, env-gated: only configured when the CI
    // release workflow provides all four ANDROID_* env vars (from
    // GitHub secrets). No passwords in the repo; local/debug and
    // unsigned CI bundle builds are unaffected when unset.
    val ksPath = System.getenv("ANDROID_KEYSTORE_PATH")
    val ksPassword = System.getenv("ANDROID_KEYSTORE_PASSWORD")
    val ksAlias = System.getenv("ANDROID_KEY_ALIAS")
    val ksKeyPassword = System.getenv("ANDROID_KEY_PASSWORD")
    val hasReleaseSigning = listOf(ksPath, ksPassword, ksAlias, ksKeyPassword)
        .all { !it.isNullOrBlank() }
    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(ksPath!!)
                storePassword = ksPassword
                keyAlias = ksAlias
                keyPassword = ksKeyPassword
            }
        }
    }

    buildTypes {
        release {
            if (hasReleaseSigning) {
                signingConfig = signingConfigs.getByName("release")
            }
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        compose = true
        // The direct flavor's AppUpdateViewModel reads
        // BuildConfig.VERSION_CODE; AGP does not
        // generate BuildConfig unless this is set explicitly.
        buildConfig = true
    }
}

dependencies {
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.activity.compose)
    // Explicit Fragment >= 1.3: transitive deps otherwise resolve an
    // older Fragment and lintVital (release bundle) fails with
    // InvalidFragmentVersionForActivityResult on MainActivity's
    // registerForActivityResult. Surfaced by the first CI
    // bundlePlayRelease run (50974259330); debug builds never ran it.
    implementation(libs.androidx.fragment.ktx)

    // Compose BOM
    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.ui)
    implementation(libs.androidx.ui.graphics)
    implementation(libs.androidx.ui.tooling.preview)
    implementation(libs.androidx.material3)
    implementation(libs.androidx.navigation.compose)
    implementation(libs.androidx.lifecycle.viewmodel.compose)
    implementation(libs.androidx.lifecycle.runtime.compose)

    // Room (offline cache for characters / letters)
    implementation(libs.androidx.room.runtime)
    implementation(libs.androidx.room.ktx)
    ksp(libs.androidx.room.compiler)

    // DataStore (device id, account email, verification state)
    implementation(libs.androidx.datastore.preferences)

    // EncryptedSharedPreferences (auth token — H5: the token must
    // never sit in plaintext DataStore where a backup can lift it)
    implementation(libs.androidx.security.crypto)

    // WorkManager (daily local reminders)
    implementation(libs.androidx.work.runtime.ktx)

    // Network
    implementation(libs.retrofit)
    implementation(libs.retrofit.converter.gson)
    implementation(libs.okhttp)
    implementation(libs.okhttp.logging)
    implementation(libs.gson)

    // Image loading (character photos served by the backend, Coil + OkHttp)
    implementation(libs.coil.compose)

    // Google Play Billing (subscriptions). The library also merges the
    // com.android.vending.BILLING permission into the manifest.
    implementation(libs.billing.ktx)

    // Local unit tests (ErrorMessagesTest: backend error -> localised key)
    testImplementation(libs.junit)
    // Navigation tests (GoTabTest): TestNavHostController + Robolectric
    // run the real tab-navigation function on the JVM, no device needed.
    testImplementation(libs.androidx.navigation.testing)
    testImplementation(libs.robolectric)
    // Virtual-time ViewModel tests (HomeViewModelTest retry wiring)
    testImplementation(libs.kotlinx.coroutines.test)
}
