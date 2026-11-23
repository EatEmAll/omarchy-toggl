import QtQuick
import Quickshell.Io

// Copies text to the Wayland clipboard through `wl-copy`, passing it on stdin.
// Text must never go on the command line: wl-copy stays alive to serve the
// selection, and its arguments would stay readable to other local accounts in
// /proc/<pid>/cmdline for as long as the clipboard holds it. The stdin side is
// capped at MAX_BYTES.
Item {
  id: root
  visible: false

  readonly property int maxBytes: 65536
  property string _text: ""
  property string _queued: ""
  property bool _hasQueued: false

  function copy(text) {
    var s = String(text === undefined || text === null ? "" : text)
    if (proc.running) { _queued = s; _hasQueued = true; return }
    _text = s
    proc.stdinEnabled = true
    proc.running = true
  }

  Process {
    id: proc
    command: ["sh", "-c", "head -c " + root.maxBytes + " | wl-copy --type text/plain"]
    onStarted: {
      write(root._text)
      root._text = ""
      stdinEnabled = false   // closes stdin so wl-copy sees end of input
    }
    onExited: {
      if (root._hasQueued) {
        var s = root._queued
        root._queued = ""
        root._hasQueued = false
        root.copy(s)
      }
    }
  }
}
