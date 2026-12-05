import QtQuick
import Quickshell
import Quickshell.Io

// Serial bridge to the Python CLI. One process at a time; every command
// prints a single JSON line which is parsed and handed to the callback.
// The state file changes too, so most UI updates arrive via the FileView and
// callbacks are only used for inline errors and results.
Item {
  id: root

  property string cliPath: ""
  // The CLI bounds its own run (per-request deadlines, a 120 s budget, a 60 s
  // lock wait); this watchdog is the last line so one stuck run can never
  // block the queue for good.
  property int watchdogMs: 240000     // > 60 s lock wait + 120 s run budget + start-up
  property bool timedOut: false
  property var queue: []
  property var current: null
  readonly property bool busy: current !== null || queue.length > 0
  readonly property string currentCommand: current ? String(current.args[0] || "") : ""

  signal finished(var args, bool ok, var result)

  visible: false

  function run(args, cb, stdinText) {
    var list = args.map(function(a) { return String(a) })
    if (list[0] === "sync") {
      // Coalesce: a queued sync already covers this request.
      for (var i = 0; i < queue.length; i++) if (queue[i].args[0] === "sync") return
    }
    queue = queue.concat([{ args: list, cb: cb || null, stdin: stdinText === undefined ? null : String(stdinText), input: "" }])
    Qt.callLater(next)
  }

  function next() {
    if (current || queue.length === 0 || !cliPath) return
    current = queue[0]
    queue = queue.slice(1)
    collector.started = false
    collector.startFailed = false
    collector.exited = false
    collector.outDone = false
    collector.errDone = false
    collector.code = -1
    // The arguments go to the CLI on stdin as one JSON line, never on the
    // command line: /proc/<pid>/cmdline is readable by every local account and
    // descriptions and tag names are private. A command's own input (the login
    // token) follows on the next line; stdin is closed after that.
    current.input = JSON.stringify(current.args) + "\n" + (current.stdin !== null ? current.stdin + "\n" : "")
    current.stdin = null
    proc.stdinEnabled = true
    // Run under `timeout -k 5` so the entire process group (sh, python3 and
    // head) is terminated on timeout instead of leaving python3 running.
    // stdout and stderr each pass through `head -c`, so the shell never
    // buffers more than maxOut / maxErr bytes whatever the CLI prints.
    var timeoutSec = Math.max(1, Math.ceil(root.watchdogMs / 1000))
    proc.command = ["timeout", "-k", "5", String(timeoutSec), "sh", "-c",
                    '{ python3 "$0" --argv-stdin 2>&1 1>&3 3>&- | head -c ' + (root.maxErr + 1) + ' >&2; } 3>&1 | head -c ' + (root.maxOut + 1),
                    root.cliPath]
    root.timedOut = false
    proc.running = true
    if (!proc.running) {
      collector.startFailed = true
      collector.exited = true
      collector.outDone = true
      collector.errDone = true
      Qt.callLater(finish)
      return
    }
    watchdog.restart()
  }

  // Output limits. The CLI keeps within them itself (cli.MAX_OUTPUT, capped
  // stderr); the command pipes both streams through `head -c` one byte past
  // them, and a run that reaches that byte is treated as failed, not parsed.
  readonly property int maxOut: 12 * 1024 * 1024 + 1024
  readonly property int maxErr: 4 * 64 * 1024 + 1024    // 64 K characters of UTF-8

  function finish() {
    if (!collector.exited || !collector.outDone || !collector.errDone || !current) return
    watchdog.stop()
    var job = current
    var timedOut = root.timedOut || collector.code === 124
    var oversized = (out.data ? out.data.byteLength : 0) > root.maxOut || (errOut.data ? errOut.data.byteLength : 0) > root.maxErr
    var raw = oversized ? "" : String(out.text || "").trim()
    var lines = raw.split("\n")
    var result = null
    try {
      result = JSON.parse(lines[lines.length - 1])
    } catch (e) {
      var err = oversized ? [] : String(errOut.text || "").trim().split("\n")
      result = { ok: false, error: { kind: "backend", message: oversized ? "The backend returned too much output"
                                     : collector.startFailed ? "The backend failed to start"
                                     : timedOut ? "The backend took too long and was stopped"
                                     : (err[err.length - 1] || ("backend exited with " + collector.code)),
                                     details: oversized ? "" : String(errOut.text || "") } }
    }
    var ok = !!(result && result.ok)
    current = null
    if (job.cb) {
      try { job.cb(ok, result) } catch (e2) { console.warn("omarchy-toggl callback failed:", e2) }
    }
    root.finished(job.args, ok, result)
    Qt.callLater(next)
  }

  Timer {
    id: watchdog
    interval: root.watchdogMs + 10000
    repeat: false
    onTriggered: {
      if (!root.current) return
      root.timedOut = true
      if (proc.running) {
        proc.running = false          // Quickshell terminates timeout, which signals the process group
      } else {
        collector.exited = true
        collector.outDone = true
        collector.errDone = true
        root.finish()
      }
    }
  }

  QtObject {
    id: collector
    property bool started: false
    property bool startFailed: false
    property bool exited: false
    property bool outDone: false
    property bool errDone: false
    property int code: -1
  }

  Process {
    id: proc
    stdout: StdioCollector {
      id: out
      waitForEnd: true
      onStreamFinished: { collector.outDone = true; root.finish() }
    }
    stderr: StdioCollector {
      id: errOut
      waitForEnd: true
      onStreamFinished: { collector.errDone = true; root.finish() }
    }
    onStarted: {
      collector.started = true
      if (root.current) {
        write(root.current.input)
        root.current.input = ""
      }
      stdinEnabled = false
    }
    onRunningChanged: {
      if (!running && root.current && !collector.started && !collector.exited) {
        collector.startFailed = true
        collector.exited = true
        collector.outDone = true
        collector.errDone = true
        root.finish()
      }
    }
    onExited: function(exitCode) {
      collector.code = exitCode
      collector.exited = true
      root.finish()
    }
  }
}
