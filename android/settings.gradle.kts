val coreOnly = providers.gradleProperty("coreOnly").isPresent
pluginManagement {
    repositories {
        if (!providers.gradleProperty("coreOnly").isPresent) google()
        mavenCentral()
        gradlePluginPortal()
    }
}
dependencyResolutionManagement {
    repositories {
        if (!coreOnly) google()
        mavenCentral()
    }
}
rootProject.name = "BluetoothRelayAndroid"
include(":ecgcore")
// Android SDK が無い環境(解析部のテストだけ回すとき)は -PcoreOnly で app を外す
// (この環境からは Google の Maven に届かないため、Android のプラグインを読まない build-core.gradle.kts を使う)
if (coreOnly) {
    rootProject.buildFileName = "build-core.gradle.kts"
} else {
    include(":app")
}
