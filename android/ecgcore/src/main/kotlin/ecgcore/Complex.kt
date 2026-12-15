package ecgcore

/** 複素数(必要な演算だけ)。 */
data class Complex(val re: Double, val im: Double) {
    operator fun plus(b: Complex) = Complex(re + b.re, im + b.im)
    operator fun minus(b: Complex) = Complex(re - b.re, im - b.im)
    operator fun times(b: Complex) = Complex(re * b.re - im * b.im, re * b.im + im * b.re)
    operator fun div(b: Complex): Complex {
        val d = b.re * b.re + b.im * b.im
        return Complex((re * b.re + im * b.im) / d, (im * b.re - re * b.im) / d)
    }
    operator fun times(s: Double) = Complex(re * s, im * s)
    operator fun div(s: Double) = Complex(re / s, im / s)
    operator fun unaryMinus() = Complex(-re, -im)

    companion object {
        val ZERO = Complex(0.0, 0.0)
        /** e の複素数乗 */
        fun exp(z: Complex): Complex {
            val m = kotlin.math.exp(z.re)
            return Complex(m * kotlin.math.cos(z.im), m * kotlin.math.sin(z.im))
        }
    }
}
