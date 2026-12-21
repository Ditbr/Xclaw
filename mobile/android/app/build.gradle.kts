plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val bridgeAar = file("libs/xclawts.aar")
val updateManifestUrl = System.getenv("XCLAW_UPDATE_MANIFEST_URL")?.takeIf { it.isNotBlank() }
    ?: "https://github.com/Ditbr/Xclaw/releases/download/android-latest/update-manifest.json"
val signingKeystore = System.getenv("XCLAW_SIGNING_KEYSTORE_PATH")?.takeIf { it.isNotBlank() }?.let { file(it) }
val signingStorePassword = System.getenv("XCLAW_SIGNING_STORE_PASSWORD")
val signingKeyAlias = System.getenv("XCLAW_SIGNING_KEY_ALIAS")
val signingKeyPassword = System.getenv("XCLAW_SIGNING_KEY_PASSWORD")
val hasReleaseSigning = signingKeystore?.isFile == true &&
    listOf(signingStorePassword, signingKeyAlias, signingKeyPassword).all { !it.isNullOrBlank() }

fun String.asJavaStringLiteral(): String = buildString {
    append('"')
    for (character in this@asJavaStringLiteral) {
        append(when (character) {
            '"' -> "\\\""
            '\\' -> "\\\\"
            '\n' -> "\\n"
            '\r' -> "\\r"
            else -> character.toString()
        })
    }
    append('"')
}

android {
    namespace = "io.xclaw.mobile"
    compileSdk = 35
    buildToolsVersion = "35.0.0"

    defaultConfig {
        applicationId = "io.xclaw.mobile"
        minSdk = 26
        targetSdk = 35
        versionCode = System.getenv("XCLAW_VERSION_CODE")?.toIntOrNull()?.takeIf { it > 0 } ?: 1
        versionName = System.getenv("XCLAW_VERSION_NAME")?.takeIf { it.isNotBlank() } ?: "0.1.0"
        buildConfigField("String", "DEFAULT_UPDATE_MANIFEST_URL", updateManifestUrl.asJavaStringLiteral())
    }

    buildFeatures {
        viewBinding = true
        buildConfig = true
    }

    signingConfigs.create("release") {
        if (hasReleaseSigning) {
            storeFile = signingKeystore
            storePassword = signingStorePassword
            keyAlias = signingKeyAlias
            keyPassword = signingKeyPassword
        }
    }

    buildTypes.named("release") {
        isMinifyEnabled = false
        if (hasReleaseSigning) signingConfig = signingConfigs.getByName("release")
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    sourceSets.named("main") {
        java.srcDir(if (bridgeAar.isFile) "src/tsnet/java" else "src/noTsnet/java")
    }
}

kotlin {
    jvmToolchain(17)
}

dependencies {
    if (bridgeAar.isFile) implementation(files(bridgeAar))

    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
    implementation("com.google.zxing:core:3.5.3")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.7")
    implementation("androidx.security:security-crypto:1.1.0-alpha06")
    implementation("androidx.biometric:biometric:1.1.0")
    implementation("androidx.browser:browser:1.8.0")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("androidx.swiperefreshlayout:swiperefreshlayout:1.1.0")
    implementation("androidx.work:work-runtime-ktx:2.9.1")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
    testImplementation("org.robolectric:robolectric:4.14.1")
}
