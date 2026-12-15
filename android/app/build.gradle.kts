plugins {
    id("com.android.application")
    kotlin("android")
}

android {
    namespace = "io.github.aoaoi.btrelay"
    compileSdk = 35

    defaultConfig {
        applicationId = "io.github.aoaoi.btrelay"
        minSdk = 26          // Android 8.0 以降
        targetSdk = 35
        // GitHub Actions の実行番号を版の番号にする(入れ直したときに新しい方だと分かるように)
        versionCode = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
        versionName = "0.1." + (System.getenv("GITHUB_RUN_NUMBER") ?: "0") +
            (System.getenv("GITHUB_SHA")?.let { " (" + it.take(7) + ")" } ?: "")
    }

    signingConfigs {
        // 毎回同じ鍵で署名して、上書きで入れ直せるようにする(自分で入れて使う用。ストア公開用ではない)
        getByName("debug") {
            storeFile = file("debug.keystore")
            storePassword = "android"
            keyAlias = "androiddebugkey"
            keyPassword = "android"
        }
    }

    buildTypes {
        getByName("debug") { signingConfig = signingConfigs.getByName("debug") }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

dependencies {
    implementation(project(":ecgcore"))
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
}
