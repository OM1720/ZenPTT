// Explicit baseline values for existing coordinator/device setup; never a wire oracle.
package app.zenptt
internal fun testPolicy(horizon: Int = 5000) = AudioPolicy(horizon.toLong(), 3, 3000, 3000, 60000, 3000)
internal fun testFloor(burstId: String, burstIndex: Long, owned: Boolean) = FloorSnapshot(burstId, burstIndex, owned, 0, 3000, 60000)
internal fun testSnapshot(channel: String, memberId: String, resumeToken: String, generation: Int, channelIncarnationId: String,
    revision: Long, participantCount: Int, eligibleFromIndex: Long, nextBurstIndex: Long, audioPolicy: AudioPolicy, floor: FloorSnapshot?) =
    SessionSnapshot(channel, memberId, resumeToken, generation, channelIncarnationId, revision, participantCount.toLong(), eligibleFromIndex, nextBurstIndex, audioPolicy, floor, 0)
internal fun testGrant(requestId: String, burstId: String, burstIndex: Long, leaseRemainingMs: Int) =
    ControlEvent.PttGranted(requestId, burstId, burstIndex, 0, leaseRemainingMs.toLong(), 60000, 0, 1)
internal fun testEnded(burstId: String, burstIndex: Long, state: String, reason: String, finalNextSequence: Long?) =
    ControlEvent.PttEnded(burstId, burstIndex, state, if (reason == "complete") "released" else reason,
        finalNextSequence, "1", if (state == "sealed") (if (reason in setOf("complete", "partial", "end_missing", "canceled", "session_lost")) reason else "partial") else null,
        finalNextSequence ?: 0, 0, 5000, if (state == "sealed") 100 else null, if (state == "sealed") 3100 else null)
internal fun testSealed(burstId: String, burstIndex: Long, finalNextSequence: Long, reason: String) =
    ControlEvent.BurstSealed(burstId, burstIndex, finalNextSequence, if (reason == "complete") reason else "partial", finalNextSequence)
internal fun testReleased(burstId: String, burstIndex: Long, reason: String) = ControlEvent.BurstReleased(burstId, burstIndex, reason, 0, 5000)
internal fun testAck(burstId: String, nextSequence: Long) = ControlEvent.UplinkAck(burstId, nextSequence, 3000)
internal fun testGaps(burstId: String, burstIndex: Long, ranges: List<AudioSequenceRange>) = ControlEvent.BurstGaps(burstId, burstIndex, ranges, "not_received")
internal fun testPong(id: Int, sentAtMs: Long) = ControlEvent.Pong(id, sentAtMs, sentAtMs, sentAtMs)
internal fun testEnvelope(direction: MediaDirection, burstId: String, firstSequence: Long, opusPackets: List<ByteArray>) =
    NetworkAudioEnvelope(direction, burstId, firstSequence, opusPackets, opusPackets.indices.map { (firstSequence + it) * 20 })
