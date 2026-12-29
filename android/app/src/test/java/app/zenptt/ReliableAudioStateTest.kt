// Isolated sender/receiver properties with explicit times and bounded capacity.
package app.zenptt

import org.junit.Assert.*
import org.junit.Test

class ReliableAudioStateTest {
    private val burst = "00112233-4455-6677-8899-aabbccddeeff"
    private val incarnation = "11111111-1111-4111-8111-111111111111"
    private fun envelope(first: Long, count: Int, timestamp: Long = 1000) = NetworkAudioEnvelope(
        MediaDirection.Downlink, burst, first, List(count) { byteArrayOf((first + it).toByte()) }, List(count) { timestamp + it * 20 },
    )
    @Test fun timestampOrderAcrossGapIsAtomicAndAllowsEquality() {
        for (valid in listOf(10000L, 10001L)) {
            val store = IncomingAudioStore()
            store.initialize(incarnation, 0); store.start(burst, 0)
            store.ingest(envelope(0, 1, 10000))
            store.gaps(burst, listOf(AudioSequenceRange(1, 1)))
            assertEquals(IncomingIngestResult.Rejected, store.ingest(envelope(2, 1, 9999)))
            val unordered = envelope(2, 2).copy(sourceTimestampsMs = listOf(10001, 9999))
            assertEquals(IncomingIngestResult.Rejected, store.ingest(unordered))
            assertEquals(ListenCursor(0, 2), store.listenCursor())
            assertEquals(IncomingIngestResult.Accepted, store.ingest(envelope(2, 1, valid)))
            assertEquals(ListenCursor(0, 3), store.listenCursor())
        }
    }

    @Test fun lateGapFrameChecksUpperNeighborAndPreservesOutput() {
        for (gapSize in 1..2) checkLateGapFrame(gapSize)
    }

    private fun checkLateGapFrame(gapSize: Int) {
        val right = 1L + gapSize
        val upper = 10000L + right * 10
        for (timestamp in listOf(10010L, upper, upper + 1)) {
            val store = IncomingAudioStore()
            store.initialize(incarnation, 0); store.start(burst, 0)
            store.ingest(envelope(0, 1, 10000))
            store.gaps(burst, listOf(AudioSequenceRange(1, gapSize.toLong())))
            store.ingest(envelope(right, 1, upper))
            val expected = if (timestamp > upper) IncomingIngestResult.Rejected else IncomingIngestResult.Accepted
            assertEquals(expected, store.ingest(envelope(1, 1, timestamp)))
            assertEquals(ListenCursor(0, right + 1), store.listenCursor())
            assertEquals(2, store.frameCount())
            assertEquals(IncomingIngestResult.Accepted, store.ingest(envelope(right + 1, 1, upper + 10)))
            store.sealed(burst, right + 2, right + 2)
            for (seq in listOf(0L, 1L, right, right + 1)) {
                val item = store.poll()
                if (seq == 1L) {
                    val loss = item as IncomingPoll.Loss
                    assertEquals(1L, loss.firstSequence)
                    assertEquals(gapSize, loss.count)
                } else {
                    val frame = item as IncomingPoll.Frame
                    assertEquals(seq, frame.sequence)
                    assertArrayEquals(byteArrayOf(seq.toByte()), frame.packet)
                }
                assertTrue(store.commit(item))
            }
            assertTrue(store.poll() is IncomingPoll.BurstEnded)
        }
    }

    @Test fun metadataReservationIsBoundedAndNeverEvictsAnOlderBurst() {
        val failures = mutableListOf<ReceiveFailure>()
        val s = IncomingAudioStore(onFailure = failures::add)
        s.initialize(incarnation, 0)
        assertTrue(s.start(burst, 0)); s.ingest(envelope(0, 1)); s.closeProtocol()
        assertTrue(s.start("22222222-2222-4222-8222-222222222222", 1))
        assertFalse(s.start("33333333-3333-4333-8333-333333333333", 2))
        assertEquals("metadata_capacity", failures.single().cause)
        val first = s.poll() as IncomingPoll.Frame
        assertEquals(burst, first.burstId); s.commit(first); first.custody.consumed()
        assertFalse(s.hasCapacity()); s.commit(s.poll()); assertTrue(s.hasCapacity())
    }
    @Test fun aSingleFrameCapacityRecoversBeforeItsBurstIsSealed() {
        val s = IncomingAudioStore(capacityFrames = 1); s.initialize(incarnation, 0); s.start(burst, 0)
        assertTrue(s.ingest(envelope(0, 2)) is IncomingIngestResult.Overflow)
        val frame = s.poll() as IncomingPoll.Frame; s.commit(frame)
        assertFalse(s.hasCapacity()); frame.custody.consumed(); assertTrue(s.hasCapacity())
        assertEquals(IncomingIngestResult.Accepted, s.ingest(envelope(1, 1)))
    }
    @Test fun negotiatedBurstSizeLimitsOutstandingFramesAndConsumptionReturnsOneCredit() {
        val other = "22222222-2222-4222-8222-222222222222"
        val store = IncomingAudioStore(policy = testPolicy().copy(maxBurstMs = 40))
        store.initialize(incarnation, 0)
        assertTrue(store.start(burst, 0))
        assertEquals(IncomingIngestResult.Accepted, store.ingest(envelope(0, 2)))
        store.sealed(burst, 2, 2)
        assertTrue(store.start(other, 1))
        val later = envelope(0, 1).copy(burstId = other)
        assertTrue(store.ingest(later) is IncomingIngestResult.Overflow)

        val first = store.poll() as IncomingPoll.Frame
        assertEquals(0L, first.sequence)
        assertTrue(store.commit(first))
        assertFalse(store.hasCapacity())
        first.custody.consumed()
        assertTrue(store.hasCapacity())
        assertEquals(IncomingIngestResult.Accepted, store.ingest(later))
        assertEquals(2, store.frameCount())
        val second = store.poll() as IncomingPoll.Frame
        assertEquals(burst, second.burstId)
        assertEquals(1L, second.sequence)
    }
    @Test fun readyFrameRefusedByLocalSenderCapacityStillCountsInFinalF() {
        val s = OutgoingAudioStore(AudioPolicy.Default.copy(maxBurstMs = 120000, audioLifetimeMs = 120000))
        s.start(burst, 0)
        repeat(3000) { assertNotNull(s.add(burst, byteArrayOf(1), 0)) }
        assertNull(s.add(burst, byteArrayOf(1), 0))
        assertEquals(3000, s.frameCount()); assertEquals(3001L, s.finish(burst))
    }
    @Test fun receiverKeepsIndependentArrivalTimeAndCopiesMutableInput() {
        val s = IncomingAudioStore(); s.initialize(incarnation, 0); s.start(burst, 0)
        val input = envelope(0, 5); s.ingest(input, 54321); input.opusPackets[0][0] = 99
        val frame = s.poll() as IncomingPoll.Frame
        assertEquals(54321L, frame.receivedAtMs)
        assertFalse(frame.packet.contentEquals(input.opusPackets[0]))
    }
    @Test fun resetBeforeStartSeedsCursorAndNeverRequiresOwnBurstSeal() {
        val s = IncomingAudioStore(); s.initialize(incarnation, 0); s.reset(ListenCursor(1, 2)); s.start(burst, 1)
        assertEquals(ListenCursor(1, 2), s.listenCursor()); s.ingest(envelope(2, 1)); s.closeProtocol()
        assertEquals(2L, (s.poll() as IncomingPoll.Frame).sequence)
    }
    @Test fun cumulativeAckIsBoundedAndNeverChangesProduction() {
        val s = OutgoingAudioStore(); s.start(burst, 1000)
        repeat(3) { s.add(burst, byteArrayOf(it.toByte()), 1000 + it * 20L) }
        assertThrows(IllegalArgumentException::class.java) { s.acknowledge(burst, 4, 4000) }
        assertEquals(3, s.frameCount()); s.acknowledge(burst, 2, 4000)
        assertEquals(1, s.frameCount()); assertEquals(3L, s.finish(burst))
        assertEquals(2L, s.nextRange(1100, 1)!!.firstSequence)
    }
    @Test fun readyEnqueueLabelsSurviveCopyAndTransportReplay() {
        val grant = ControlEvent.PttGranted("1", burst, 0, 1010, 4010, 61010, 10, 1)
        val s = OutgoingAudioStore(); s.start(burst, 1000, grant)
        val packet = byteArrayOf(1); s.add(burst, packet, 1020); packet[0] = 9
        val first = s.nextRange(1020, 1)!!; s.markRangeSent(first, 1, 1020)
        assertNull(s.nextRange(1040, 1)); val replay = s.nextRange(1040, 2)!!
        assertEquals(listOf(1030L), replay.sourceTimestampsMs); assertArrayEquals(byteArrayOf(1), replay.packets.single())
        assertTrue(replay.retransmit)
    }
    @Test fun expiryIsStrictAndSkipPersistsUntilAckWithoutReducingF() {
        val s = OutgoingAudioStore(); s.start(burst, 1000); s.add(burst, byteArrayOf(1), 1000)
        s.add(burst, byteArrayOf(2), 1020)
        assertEquals(2, s.nextRange(6000, 2)!!.packets.size)
        assertEquals(listOf(PendingUplinkSkip(burst, 1)), s.pendingSkips(6001))
        assertEquals(1L, s.nextRange(6001, 2)!!.firstSequence)
        assertEquals(listOf(PendingUplinkSkip(burst, 1)), s.pendingSkips(6002))
        s.acknowledge(burst, 1, null); assertTrue(s.pendingSkips(6002).isEmpty()); assertEquals(2L, s.finish(burst))
    }
    @Test fun timestampRefusalNeverSkipsEarlierLiveFrames() {
        val s = OutgoingAudioStore(); s.start(burst, 0)
        repeat(3) { s.add(burst, byteArrayOf(it.toByte()), it * 20L) }
        s.reject(burst, 1, 2, "invalid_timestamp")
        assertTrue(s.pendingSkips(100).isEmpty()); val first = s.nextRange(100, 1)!!
        assertEquals(0L, first.firstSequence); assertEquals(1, first.packets.size)
        s.markRangeSent(first, 1, 100); assertEquals(2L, s.nextRange(100, 1)!!.firstSequence)
        assertEquals(3L, s.finish(burst))
    }
    @Test fun byteCeilingAndEndOrderingUseTimestampOverhead() {
        val s = OutgoingAudioStore(); s.start(burst, 0)
        listOf(1275, 1275, 1275, 207, 1).forEach { s.add(burst, ByteArray(it) { 1 }, 0) }
        s.finish(burst); assertTrue(s.sendableEnds(1).isEmpty())
        val first = s.nextRange(0, 1)!!; assertEquals(4, first.packets.size)
        assertEquals(4096, AudioFrameCodec.encode(NetworkAudioEnvelope(MediaDirection.Uplink, burst, 0, first.packets, first.sourceTimestampsMs)).size)
        s.markRangeSent(first, 1, 0); s.markRangeSent(s.nextRange(0, 1)!!, 1, 0)
        assertEquals(listOf(PendingBurstEnd(burst, 5)), s.sendableEnds(1))
    }
    @Test fun encoderTailCrossingResumedBurstDeadlineIsCountedButNeverSent() {
        val store = OutgoingAudioStore()
        val grant = ControlEvent.PttGranted("1", burst, 0, 1000, 4000, 61000, 37, 1)
        store.start(burst, 963, grant)
        val resumed = store.start(burst, 60960, grant.copy(leaseExpiresAtMs = 61000))
        assertTrue(resumed.producerAllowed(60962))
        assertNotNull(store.add(burst, byteArrayOf(1), 60963)) // Exactly at B in server time.
        assertTrue(resumed.producerAllowed(60963)) // Next encode begins before the cutoff closes.
        assertNull(store.add(burst, byteArrayOf(2), 60966)) // Encoder returns at B + 3.
        assertEquals(2L, store.finish(burst))
        for (generation in 2L..3L) {
            val range = store.nextRange(60967, generation)!!
            assertEquals(0L, range.firstSequence)
            assertEquals(listOf(61000L), range.sourceTimestampsMs)
            store.markRangeSent(range, generation, 60967)
            assertNull(store.nextRange(60967, generation))
        }
    }

    @Test fun absoluteLimitsAndBackwardClockCannotBeRenewedByResume() {
        val grant = ControlEvent.PttGranted("1", burst, 0, 1000, 4000, 61000, 0, 1)
        val b = OutgoingBurst(burst, 1000, grant = grant)
        assertTrue(b.producerAllowed(4000)); assertFalse(b.producerAllowed(4001))
        b.updateGrant(grant.copy(leaseExpiresAtMs = 5000)); assertTrue(b.producerAllowed(5000))
        b.add(byteArrayOf(1), 2000)
        assertFalse(b.producerAllowed(1999))
        assertThrows(IllegalArgumentException::class.java) { b.updateGrant(grant.copy(clockOffsetMs = 1)) }
        b.release(); assertFalse(b.producerAllowed(2001))
    }
    @Test fun actualCountBoundIsIndependentOfRetainedPayload() {
        val s = OutgoingAudioStore(); s.start(burst, 0)
        repeat(3000) { assertNotNull(s.add(burst, byteArrayOf(1), it * 20L)) }
        assertNull(s.add(burst, byteArrayOf(1), 60000)); assertEquals(3000L, s.finish(burst))
        assertTrue(s.frameCount() < 3000)
    }
    @Test fun custodyCursorAdvancesAtStorageAndCreditReturnsOnlyOnConsumption() {
        val s = IncomingAudioStore(capacityFrames = 2); s.initialize(incarnation, 0); s.start(burst, 0)
        assertEquals(IncomingIngestResult.Accepted, s.ingest(envelope(0, 2), 900000))
        assertEquals(ListenCursor(0, 2), s.listenCursor()); assertFalse(s.hasCapacity())
        s.sealed(burst, 2, 2); val first = s.poll() as IncomingPoll.Frame
        assertTrue(s.commit(first)); assertFalse(s.hasCapacity())
        first.custody.consumed(); assertTrue(s.hasCapacity()); first.custody.consumed(); assertEquals(1, s.frameCount())
    }
    @Test fun resetAndNewIncarnationPreserveOldestCustodyAndOriginalIdentity() {
        val s = IncomingAudioStore(); s.initialize(incarnation, 0); s.start(burst, 0); s.ingest(envelope(0, 2))
        s.reset(ListenCursor(3, 0)); assertEquals(ListenCursor(3, 0), s.listenCursor())
        s.initialize("22222222-2222-4222-8222-222222222222", 0); s.start(burst, 0); s.ingest(envelope(0, 1))
        val first = s.poll() as IncomingPoll.Frame; assertEquals(incarnation, first.incarnationId); s.commit(first); first.custody.consumed()
        val second = s.poll() as IncomingPoll.Frame; s.commit(second); second.custody.consumed()
        assertTrue(s.commit(s.poll() as IncomingPoll.BurstEnded))
        s.sealed(burst, 1, 1)
        assertEquals("22222222-2222-4222-8222-222222222222", (s.poll() as IncomingPoll.Frame).incarnationId)
    }
    @Test fun capacityFailureAcceptsOnlyAReservedPrefixAndRecoveryNeedNotWaitForEmpty() {
        val failures = mutableListOf<ReceiveFailure>()
        val s = IncomingAudioStore(capacityFrames = 2, onFailure = failures::add)
        s.initialize(incarnation, 0); s.start(burst, 0)
        val result = s.ingest(envelope(0, 3)) as IncomingIngestResult.Overflow
        assertEquals(ListenCursor(0, 2), result.cursor); assertEquals("intake_refused", failures.single().phase)
        s.reset(ListenCursor(0, 2)); s.closeProtocol()
        val frame = s.poll() as IncomingPoll.Frame; s.commit(frame); frame.custody.consumed()
        assertTrue(s.hasCapacity()); assertEquals(1, s.frameCount())
    }
    @Test fun malformedSuffixAndConflictingConsumedReplayRefuseWholeEnvelope() {
        val s = IncomingAudioStore(); s.initialize(incarnation, 0); s.start(burst, 0)
        s.ingest(envelope(0, 5)); val first = s.poll() as IncomingPoll.Frame; s.commit(first); first.custody.consumed()
        val conflict = envelope(0, 6).copy(opusPackets = listOf(byteArrayOf(99)) + envelope(0, 6).opusPackets.drop(1))
        assertEquals(IncomingIngestResult.Rejected, s.ingest(conflict)); assertEquals(ListenCursor(0, 5), s.listenCursor())
        assertEquals(IncomingIngestResult.Rejected, s.ingest(envelope(5, 2, 1080).copy(sourceTimestampsMs = listOf(1100, 1090))))
        assertEquals(ListenCursor(0, 5), s.listenCursor())
        assertEquals(IncomingIngestResult.Accepted, s.ingest(envelope(0, 5)))
        assertEquals(4, s.frameCount())
    }
    @Test fun gapsCannotOverwriteHeldAudioAndUnknownFStaysUnknown() {
        val s = IncomingAudioStore(); s.initialize(incarnation, 0); s.start(burst, 0); s.ingest(envelope(0, 2))
        s.gaps(burst, listOf(AudioSequenceRange(0, 4))); s.sealed(burst, null, 4)
        repeat(2) { val frame = s.poll() as IncomingPoll.Frame; s.commit(frame); frame.custody.consumed() }
        val gap = s.poll() as IncomingPoll.Loss; assertEquals(2L, gap.firstSequence); assertEquals(2, gap.count); s.commit(gap)
        assertTrue(s.commit(s.poll() as IncomingPoll.BurstEnded)); assertTrue(s.isEmpty())
        s.start(burst, 0); assertTrue(s.isEmpty())
    }
    @Test fun cleanupClosesPrefixAndExceptionalLossIsSeparateFromIntake() {
        val failures = mutableListOf<ReceiveFailure>(); val s = IncomingAudioStore(onFailure = failures::add)
        s.initialize(incarnation, 0); s.start(burst, 0); s.ingest(envelope(0, 1)); s.clear()
        val frame = s.poll() as IncomingPoll.Frame; s.commit(frame); frame.custody.lost("decode_failure"); frame.custody.lost("duplicate")
        assertEquals(0, s.frameCount()); assertEquals("custody_lost", failures.single().phase)
        assertEquals(incarnation, failures.single().incarnationId); assertTrue(s.commit(s.poll()))
    }
}
