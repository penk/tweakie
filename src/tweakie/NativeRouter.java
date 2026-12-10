import app.freerouting.Freerouting;
import app.freerouting.autoroute.BatchAutorouter;
import app.freerouting.board.BoardObserverAdaptor;
import app.freerouting.board.FixedState;
import app.freerouting.board.ItemIdentificationNumberGenerator;
import app.freerouting.board.RoutingBoard;
import app.freerouting.board.Trace;
import app.freerouting.board.Via;
import app.freerouting.core.RoutingJob;
import app.freerouting.core.RoutingJobState;
import app.freerouting.core.StoppableThread;
import app.freerouting.designforms.specctra.DsnFile;
import app.freerouting.designforms.specctra.SpecctraSesFileWriter;
import app.freerouting.interactive.HeadlessBoardManager;
import app.freerouting.management.analytics.FRAnalytics;
import app.freerouting.settings.GlobalSettings;
import app.freerouting.core.scoring.BoardStatistics;

import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.util.HashSet;
import java.util.Locale;
import java.util.UUID;

// Invokes the stock Freerouting 2.1 batch engine without launching the GUI or scheduler.
// Checkpoints are written only on the router's own thread between routing operations.
class NativeRouter {
    public static void main(String[] args) throws IOException {
        var input = Path.of(args[0]);
        var output = Path.of(args[1]);
        var maxPasses = Integer.parseInt(args[2]);
        var reverseDirections = args[3].equals("reverse-directions");

        GlobalSettings.setUserDataPath(Path.of(".").toAbsolutePath());
        Freerouting.globalSettings = new GlobalSettings();
        Freerouting.globalSettings.usageAndDiagnosticData.disableAnalytics = true;
        FRAnalytics.setEnabled(false);

        var job = new RoutingJob(UUID.randomUUID());
        job.setInput(input.toFile());
        job.state = RoutingJobState.RUNNING;
        var manager = new HeadlessBoardManager(Locale.ROOT, job);
        try (var stream = Files.newInputStream(input)) {
            var result = manager.loadFromSpecctraDsn(
                stream, new BoardObserverAdaptor(), new ItemIdentificationNumberGenerator());
            if (result != DsnFile.ReadResult.OK) {
                throw new IOException("Freerouting DSN load failed: " + result);
            }
        }

        job.board = manager.get_routing_board();
        var netsFile = Path.of("repair-nets.txt");
        if (Files.isRegularFile(netsFile)) {
            limitToOpenNets(job.board, netsFile);
        }
        job.routerSettings = manager.get_settings().autoroute_settings;
        job.routerSettings.set_start_pass_no(1);
        // The batch engine uses the stop-pass setting, separate from the CLI maxPasses field.
        job.routerSettings.set_stop_pass_no(maxPasses);
        job.routerSettings.setRunFanout(false);
        job.routerSettings.setRunOptimizer(false);
        job.routerSettings.save_intermediate_stages = true;
        if (reverseDirections) {
            for (int layer = 0; layer < job.board.get_layer_count(); layer++) {
                job.routerSettings.set_preferred_direction_is_horizontal(
                    layer, !job.routerSettings.get_preferred_direction_is_horizontal(layer));
            }
        }

        job.thread = new StoppableThread() {
            @Override
            protected void thread_action() {
                throw new UnsupportedOperationException();
            }
        };
        var router = new BatchAutorouter(job);
        int[] bestIncomplete = {Integer.MAX_VALUE};
        long[] lastCheckpoint = {0};
        router.addBoardUpdatedEventListener(event -> {
            var counters = event.getRouterCounters();
            int incomplete = counters.incompleteCount;
            long now = System.nanoTime();
            if (incomplete >= bestIncomplete[0]
                || (incomplete != 0 && now - lastCheckpoint[0] < 500_000_000L)) {
                return;
            }
            checkpoint(event.getBoard(), input, output);
            bestIncomplete[0] = incomplete;
            lastCheckpoint[0] = now;
            System.out.printf("checkpoint pass=%d incomplete=%d%n", counters.passCount, incomplete);
        });
        var passOutput = output.resolveSibling("pass.ses");
        int[] bestPassIncomplete = {Integer.MAX_VALUE};
        router.addBoardSnapshotEventListener(event -> {
            var board = event.getBoard();
            int incomplete = new BoardStatistics(board).connections.incompleteCount;
            if (incomplete <= bestPassIncomplete[0]) {
                checkpoint(board, input, passOutput);
                bestPassIncomplete[0] = incomplete;
                System.out.printf("pass-checkpoint pass=%d incomplete=%d%n",
                    job.routerSettings.get_start_pass_no(), incomplete);
            }
        });
        router.runBatchLoop();
        System.out.printf("finished next_pass=%d limit=%d%n",
            job.routerSettings.get_start_pass_no(), maxPasses);
    }

    private static void limitToOpenNets(RoutingBoard board, Path path) throws IOException {
        var openNets = new HashSet<>(Files.readAllLines(path));
        var present = new HashSet<String>();
        var rules = board.rules;
        var inactive = rules.get_new_net_class("tweakie-inactive");
        inactive.is_ignored_by_autorouter = true;
        for (int number = 1; number <= rules.nets.max_net_no(); number++) {
            var net = rules.nets.get(number);
            if (net == null) {
                continue;
            }
            if (openNets.contains(net.name)) {
                present.add(net.name);
            } else {
                net.set_class(inactive);
            }
        }
        if (!present.equals(openNets)) {
            openNets.removeAll(present);
            throw new IOException("The open nets are missing from the DSN: " + openNets);
        }
        for (var item : board.get_items()) {
            if ((item instanceof Trace || item instanceof Via)
                && item.get_fixed_state() != FixedState.SYSTEM_FIXED) {
                throw new IOException("KiCad seed copper did not arrive as fixed DSN wiring");
            }
        }
        System.out.printf("repair nets=%d, fixed input copper%n", present.size());
    }

    private static void checkpoint(RoutingBoard board, Path input, Path output) {
        var temporary = output.resolveSibling(output.getFileName() + ".tmp");
        try {
            try (var stream = Files.newOutputStream(temporary)) {
                if (!SpecctraSesFileWriter.write(board, stream, input.getFileName().toString())) {
                    throw new IOException("Freerouting SES export failed");
                }
            }
            Files.move(temporary, output, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
        } catch (IOException error) {
            throw new UncheckedIOException(error);
        }
    }
}
