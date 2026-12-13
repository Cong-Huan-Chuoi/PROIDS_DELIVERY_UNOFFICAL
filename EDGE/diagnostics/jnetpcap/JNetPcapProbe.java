import org.jnetpcap.Pcap;
import org.jnetpcap.PcapStat;
import org.jnetpcap.PcapHandler;
import org.jnetpcap.packet.PcapPacket;
import org.jnetpcap.packet.PcapPacketHandler;

import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicBoolean;

public class JNetPcapProbe {

    public static void main(String[] args) throws Exception {

        String mode = args[0];
        String device = args[1];
        int duration = Integer.parseInt(args[2]);

        StringBuilder err = new StringBuilder();

        AtomicLong packets = new AtomicLong(0);
        AtomicLong calls = new AtomicLong(0);
        AtomicLong timeouts = new AtomicLong(0);
        AtomicLong errors = new AtomicLong(0);

        AtomicBoolean running = new AtomicBoolean(true);

        Pcap pcap = Pcap.openLive(
            device,
            65536,
            Pcap.MODE_PROMISCUOUS,
            100,
            err
        );

        if (pcap == null) {
            throw new IllegalStateException(err.toString());
        }

        System.out.println("Mode: " + mode);
        System.out.println("Device: " + device);
        System.out.println("Libpcap: " + Pcap.libVersion());
        System.out.println("Datalink: " + pcap.datalink());
        System.out.println("Open message: " + err);
        System.out.println(
            "DISPATCH_BUFFER_FULL: "
            + Pcap.DISPATCH_BUFFER_FULL
        );

        if (!mode.equals("D")) {

            int rc = pcap.setNonBlock(
                Pcap.MODE_NON_BLOCKING,
                err
            );

            if (rc != 0) {
                pcap.close();
                throw new IllegalStateException(
                    "setNonBlock failed: " + err
                );
            }
        }

        System.out.println(
            "NonBlock: " + pcap.getNonBlock(err)
        );

        PcapHandler<String> rawHandler =
            (user, seconds, useconds, caplen, len, buffer) ->
                packets.incrementAndGet();

        PcapPacketHandler<String> decodedHandler =
            (packet, user) ->
                packets.incrementAndGet();

        Thread stopper = new Thread(() -> {
            try {
                Thread.sleep(duration * 1000L);
                running.set(false);

                if (mode.equals("D")) {
                    pcap.breakloop();
                }

            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
        });

        stopper.setDaemon(true);

        System.out.println("CAPTURE_READY");
        System.out.flush();

        stopper.start();

        try {

            switch (mode) {

                case "A":

                    PcapPacket packet = new PcapPacket(65536);

                    while (running.get()) {

                        int rc = pcap.nextEx(packet);

                        calls.incrementAndGet();

                        if (rc == 1) {
                            packets.incrementAndGet();

                        } else if (rc == 0) {
                            timeouts.incrementAndGet();
                            Thread.sleep(1);

                        } else {
                            errors.incrementAndGet();
                            System.out.println("nextEx rc=" + rc);
                            break;
                        }
                    }

                    break;

                case "B":

                    while (running.get()) {

                        int rc = pcap.dispatch(
                            64,
                            rawHandler,
                            device
                        );

                        calls.incrementAndGet();

                        if (rc == 0) {
                            timeouts.incrementAndGet();
                            Thread.sleep(1);

                        } else if (rc < 0) {
                            errors.incrementAndGet();
                            System.out.println("dispatch rc=" + rc);
                            break;
                        }
                    }

                    break;

                case "C":

                    while (running.get()) {

                        int rc = pcap.dispatch(
                            64,
                            decodedHandler,
                            device
                        );

                        calls.incrementAndGet();

                        if (rc == 0) {
                            timeouts.incrementAndGet();
                            Thread.sleep(1);

                        } else if (rc < 0) {
                            errors.incrementAndGet();
                            System.out.println("dispatch rc=" + rc);
                            break;
                        }
                    }

                    break;

                case "D":

                    calls.incrementAndGet();

                    int rc = pcap.loop(
                        Pcap.DISPATCH_BUFFER_FULL,
                        decodedHandler,
                        device
                    );

                    System.out.println("loop rc=" + rc);

                    if (rc < 0 && rc != -2) {
                        errors.incrementAndGet();
                    }

                    break;

                default:

                    throw new IllegalArgumentException(
                        "Unknown mode: " + mode
                    );
            }

        } finally {

            running.set(false);

            stopper.interrupt();
            stopper.join();

            PcapStat stats = new PcapStat();

            int statsRc = pcap.stats(stats);

            System.out.println();
            System.out.println("========== PROBE RESULTS ==========");
            System.out.println("Mode             : " + mode);
            System.out.println("Java packets     : " + packets.get());
            System.out.println("API calls        : " + calls.get());
            System.out.println("Empty reads      : " + timeouts.get());
            System.out.println("API errors       : " + errors.get());
            System.out.println("Pcap stats rc    : " + statsRc);
            System.out.println("Pcap recv        : " + stats.getRecv());
            System.out.println("Pcap drop        : " + stats.getDrop());
            System.out.println("Pcap ifdrop      : " + stats.getIfDrop());

            pcap.close();

            System.out.println("CAPTURE_CLOSED");
        }
    }
}
