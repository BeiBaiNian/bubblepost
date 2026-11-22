plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val releaseStoreFile = providers.gradleProperty("BUBBLEPOST_STORE_FILE").orNull
val releaseStorePassword = providers.gradleProperty("BUBBLEPOST_STORE_PASSWORD").orNull
val releaseKeyAlias = providers.gradleProperty("BUBBLEPOST_KEY_ALIAS").orNull
val releaseKeyPassword = providers.gradleProperty("BUBBLEPOST_KEY_PASSWORD").orNull
val signingValues = listOf(releaseStoreFile, releaseStorePassword, releaseKeyAlias, releaseKeyPassword)
val providedSigningValues = signingValues.count { !it.isNullOrBlank() }
require(providedSigningValues == 0 || providedSigningValues == 4) {
    "Release signing requires all four BUBBLEPOST_* properties or none of them."
}
val hasReleaseSigning = providedSigningValues == 4

android {
    namespace = "com.bubblepost.pet"
    compileSdk = 35
    buildToolsVersion = "35.0.0"

    defaultConfig {
        applicationId = "com.bubblepost.pet"
        minSdk = 26
        targetSdk = 35
        versionCode = 7
        versionName = "1.0.6"
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(releaseStoreFile!!)
                storePassword = releaseStorePassword
                keyAlias = releaseKeyAlias
                keyPassword = releaseKeyPassword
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
                "proguard-rules.pro",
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
}

dependencies {
    testImplementation("junit:junit:4.13.2")
}
