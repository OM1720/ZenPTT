// Merges touch, accessibility, and hardware PTT inputs into first-down and last-up edges.
package app.zenptt

internal enum class PttInputSource { Touch, Accessibility, Hardware }

internal class PttInputLatch(
    private val onFirstDown: (PttInputSource) -> Unit,
    private val onLastUp: (String) -> Unit,
) {
    private val active = mutableSetOf<PttInputSource>()

    @Synchronized
    fun down(source: PttInputSource) {
        if (active.add(source) && active.size == 1) onFirstDown(source)
    }

    @Synchronized
    fun up(source: PttInputSource, reason: String = "released") {
        if (active.remove(source) && active.isEmpty()) onLastUp(reason)
    }

    @Synchronized
    fun clear() = active.clear()
}
