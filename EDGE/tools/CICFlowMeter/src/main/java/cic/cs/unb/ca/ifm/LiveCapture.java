package cic.cs.unb.ca.ifm;

import cic.cs.unb.ca.jnetpcap.BasicPacketInfo;
import cic.cs.unb.ca.jnetpcap.FlowFeature;
import cic.cs.unb.ca.jnetpcap.FlowGenerator;
import cic.cs.unb.ca.jnetpcap.PacketReader;

import org.jnetpcap.Pcap;
import org.jnetpcap.PcapStat;
import org.jnetpcap.packet.PcapPacket;
import org.jnetpcap.packet.PcapPacketHandler;

import java.io.PrintStream;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;

public final class LiveCapture {

    private static final int SNAPLEN = 64 * 1024;

    private static final int READ_TIMEOUT_MS = 100;

    private static final long FLOW_TIMEOUT_US =
            120_000_000L;

    private static final long ACTIVITY_TIMEOUT_US =
            5_000_000L;

    private static final long SWEEP_INTERVAL_MS = 250L;

    private static final long STATS_INTERVAL_MS = 5000L;

    private final AtomicBoolean running =
            new AtomicBoolean(true);

    private final AtomicLong totalPackets =
            new AtomicLong();

    private final AtomicLong validPackets =
            new AtomicLong();

    private final AtomicLong ignoredPackets =
            new AtomicLong();

    private final AtomicLong parserErrors =
            new AtomicLong();

    private final AtomicLong emittedFlows =
            new AtomicLong();

    private final AtomicLong rejectedFlows =
            new AtomicLong();

    private final FlowGenerator flowGenerator =
            new FlowGenerator(
                    true,
                    FLOW_TIMEOUT_US,
                    ACTIVITY_TIMEOUT_US
            );

    private final ScheduledExecutorService scheduler =
            Executors.newSingleThreadScheduledExecutor();

    private final String device;
    private final PrintStream flowOutput;
    private final boolean ndjson;

    public LiveCapture(String device) {
        this(device, System.out, false);
    }

    private LiveCapture(String device, PrintStream flowOutput, boolean ndjson) {
        this.device = device;
        this.flowOutput = flowOutput;
        this.ndjson = ndjson;
    }

    private void printStats() {

        System.err.printf(
                "[STATS] packets=%d valid=%d ignored=%d "
                + "parser_errors=%d active_flows=%d "
                + "emitted_flows=%d rejected_flows=%d%n",

                totalPackets.get(),
                validPackets.get(),
                ignoredPackets.get(),
                parserErrors.get(),
                flowGenerator.getCurrentFlowCount(),
                emittedFlows.get(),
                rejectedFlows.get()
        );
    }

    private void configureFlowListener(Pcap pcap) {

        flowGenerator.addFlowListener(flow -> {

            if (flowOutput.checkError()) {
                return;
            }

            if (flow.packetCount() <= 1) {
                rejectedFlows.incrementAndGet();
                return;
            }

            if (flow.getProtocol() != 6
                    && flow.getProtocol() != 17) {

                rejectedFlows.incrementAndGet();
                return;
            }

            if (flow.getFlowDuration() <= 0) {
                rejectedFlows.incrementAndGet();
                return;
            }

            String record =
                    flow.dumpFlowBasedFeaturesEx();

            String[] columns = record.split(",", -1);

            if (columns.length != 84) {
                rejectedFlows.incrementAndGet();
                return;
            }

            StringBuilder json = ndjson
                    ? new StringBuilder("{\"src_port\":")
                        .append(flow.getSrcPort())
                        .append(",\"dst_port\":")
                        .append(flow.getDstPort())
                        .append(",\"protocol\":")
                        .append(flow.getProtocol())
                        .append(",\"features\":[")
                    : null;

            // Model features:
            // Protocol: index 5
            // Flow Duration ... Idle Min: index 7..82
            for (int i = 5; i <= 82; i++) {

                if (i == 6) {
                    continue;
                }

                try {
                    double value =
                            Double.parseDouble(columns[i]);

                    if (!Double.isFinite(value)) {
                        rejectedFlows.incrementAndGet();
                        return;
                    }

                    if (ndjson) {
                        if (i != 5) {
                            json.append(',');
                        }
                        json.append(value);
                    }

                } catch (NumberFormatException e) {
                    rejectedFlows.incrementAndGet();
                    return;
                }
            }

            flowOutput.println(ndjson ? json.append("]}").toString() : record);
            // checkError also flushes the stream so M1 can consume this line now.
            if (flowOutput.checkError()) {
                System.err.println("[LIVE] Flow output closed");
                running.set(false);
                pcap.breakloop();
                return;
            }

            emittedFlows.incrementAndGet();
        });
    }

    public void run() {

        StringBuilder errbuf = new StringBuilder();

        final long captureBufferBytes = 64L * 1024L * 1024L;

        final Pcap pcap = Pcap.create(device, errbuf);

        if (pcap == null) {
            throw new IllegalStateException(
                    "Cannot create capture: " + errbuf
            );
        }

        try {
            int rc;

            rc = pcap.setSnaplen(SNAPLEN);
            if (rc != 0) {
                throw new IllegalStateException(
                        "setSnaplen failed: " + rc
                );
            }

            rc = pcap.setPromisc(Pcap.MODE_PROMISCUOUS);
            if (rc != 0) {
                throw new IllegalStateException(
                        "setPromisc failed: " + rc
                );
            }

            rc = pcap.setTimeout(READ_TIMEOUT_MS);
            if (rc != 0) {
                throw new IllegalStateException(
                        "setTimeout failed: " + rc
                );
            }

            rc = pcap.setBufferSize(captureBufferBytes);
            if (rc != 0) {
                throw new IllegalStateException(
                        "setBufferSize failed: " + rc
                );
            }

            rc = pcap.activate();

            if (rc < 0) {
                throw new IllegalStateException(
                        "activate failed: " + rc + " " + pcap.getErr()
                );
            }

            if (rc > 0) {
                System.err.println(
                        "[WARNING] activate: " + rc
                        + " " + pcap.getErr()
                );
            }

            System.err.println(
                    "[LIVE] Capture buffer requested: 64 MiB"
            );

            System.err.println(
                    "[LIVE] Capture activation result: " + rc
            );

        } catch (RuntimeException | Error e) {
            pcap.close();
            throw e;
        }

        configureFlowListener(pcap);

        final Thread captureThread =
                Thread.currentThread();

        Thread shutdownHook = new Thread(() -> {

            running.set(false);

            try {
                pcap.breakloop();

                System.err.println(
                        "[SHUTDOWN] Waiting for capture thread"
                );

                long shutdownStart = System.nanoTime();

                captureThread.join();

                double shutdownWaitMs =
                        (System.nanoTime() - shutdownStart)
                        / 1_000_000.0;

                System.err.printf(
                        "[SHUTDOWN] Capture thread completed "
                        + "in %.3f ms%n",
                        shutdownWaitMs
                );

            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }

        }, "live-capture-shutdown");

        Runtime.getRuntime().addShutdownHook(shutdownHook);

        try {

            if (!ndjson) {
                flowOutput.println(FlowFeature.getHeader());
            }

            System.err.println(
                    "[LIVE] Listening on " + device
            );

            System.err.println(
                    "[LIVE] IPv4 TCP/UDP only"
            );

            System.err.println(
                    "[LIVE] Raw features, no scaling"
            );

            scheduler.scheduleAtFixedRate(() -> {

                try {
                    long nowMicros =
                            System.currentTimeMillis()
                            * 1000L;

                    flowGenerator.expireFlows(nowMicros);

                } catch (Exception e) {

                    System.err.println(
                            "[ERROR] Timeout sweep: "
                            + e.getMessage()
                    );
                }

            }, SWEEP_INTERVAL_MS,
               SWEEP_INTERVAL_MS,
               TimeUnit.MILLISECONDS);

            scheduler.scheduleAtFixedRate(
                    this::printStats,
                    STATS_INTERVAL_MS,
                    STATS_INTERVAL_MS,
                    TimeUnit.MILLISECONDS
            );

            PcapPacketHandler<String> handler =
                    (packet, user) -> {

                if (!running.get()) {
                    return;
                }

                totalPackets.incrementAndGet();

                BasicPacketInfo info;

                try {

                    info = PacketReader.getBasicPacketInfo(
                            packet,
                            true,
                            false
                    );

                } catch (Exception e) {

                    parserErrors.incrementAndGet();
                    return;
                }

                if (info == null) {
                    ignoredPackets.incrementAndGet();
                    return;
                }

                int protocol = info.getProtocol();

                if (protocol != 6 && protocol != 17) {
                    ignoredPackets.incrementAndGet();
                    return;
                }

                validPackets.incrementAndGet();

                flowGenerator.addPacket(info);
            };

            int nonBlockResult = pcap.setNonBlock(
                    Pcap.MODE_NON_BLOCKING,
                    errbuf
            );

            if (nonBlockResult != 0) {
                throw new IllegalStateException(
                        "Cannot enable non-blocking mode: " + errbuf
                );
            }

            final PcapPacket packet = new PcapPacket(
                    org.jnetpcap.nio.JMemory.Type.POINTER
            );

            System.err.println(
                    "[LIVE] Capture mode: non-blocking nextEx"
            );

            while (running.get()) {

                int result = pcap.nextEx(packet);

                if (result == 1) {

                    handler.nextPacket(packet, device);

                } else if (result == 0) {

                    try {
                        Thread.sleep(1L);
                    } catch (InterruptedException e) {
                        Thread.currentThread().interrupt();
                        running.set(false);
                        break;
                    }

                } else if (result == -2) {

                    break;

                } else {

                    throw new IllegalStateException(
                            "Capture error: " + pcap.getErr()
                    );
                }
            }

        } finally {

            running.set(false);

            scheduler.shutdownNow();

            try {
                scheduler.awaitTermination(
                        2L,
                        TimeUnit.SECONDS
                );
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }

            int flushed =
                    flowGenerator.flushCurrentFlows();

            flowOutput.flush();

            System.err.println(
                    "[LIVE] Flushed flows: " + flushed
            );

            printStats();

            try {

                PcapStat nativeStats = new PcapStat();

                int statsResult = pcap.stats(nativeStats);

                System.err.printf(
                        "[PCAP] stats_rc=%d recv=%d drop=%d ifdrop=%d%n",
                        statsResult,
                        nativeStats.getRecv(),
                        nativeStats.getDrop(),
                        nativeStats.getIfDrop()
                );

            } catch (Exception e) {

                System.err.println(
                        "[PCAP] Stats error: " + e.getMessage()
                );

            } finally {

                pcap.close();
            }

            System.err.println("[LIVE] Capture stopped");
        }
    }

    public static void main(String[] args) {

        boolean ndjson = args.length == 2 && "--ndjson".equals(args[1]);
        if (args.length != 1 && !ndjson) {

            System.err.println(
                    "Usage: LiveCapture <interface> [--ndjson]"
            );

            System.exit(1);
        }

        PrintStream flowOutput = System.out;
        if (ndjson) {
            // Redirect console logs before FlowGenerator initializes its logger.
            System.setOut(System.err);
        }
        new LiveCapture(args[0], flowOutput, ndjson).run();
    }
}
