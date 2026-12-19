plugins {
    id("com.android.application")
    kotlin("android")
}

android {
    namespace = "io.github.aoaoi.btrelay"
    compileSdk = 35

    defaultConfig {
        applicationId = "io.github.aoaoi.btrelay"
        minSdk = 22          // Android 5.1 以降(デモで使う FTJ152C / arrows M02 に合わせる)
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
        // Android 7.x 以前に無い Java の標準ライブラリ(java.util の新しい関数など)を使っても動くようにする
        isCoreLibraryDesugaringEnabled = true
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }

    lint {
        // Android 5.1 に無いAPIを呼んでいたらビルドを止める(実機が手元に無くても気づけるように)
        checkDependencies = true
        checkOnly += "NewApi"
        error += "NewApi"
        abortOnError = true
        checkReleaseBuilds = false
    }
}

dependencies {
    implementation(project(":ecgcore"))
    implementation("com.squareup.okhttp3:okhttp:4.12.0")     // Android 5.0 以降で使える
    coreLibraryDesugaring("com.android.tools:desugar_jdk_libs:2.1.4")
}
