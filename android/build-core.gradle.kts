// -PcoreOnly のときだけ使う(解析部 ecgcore のテストだけを回す。Android SDK が要らない)
plugins {
    kotlin("jvm") version "2.1.0" apply false
}
