// Meeting Notes.app launcher: runs the Python server as a child process so macOS privacy
// permissions (Screen & System Audio Recording, Microphone) are attributed to this app,
// not to the shared Python interpreter. Forwards SIGTERM/SIGINT so recordings finalize.
import Foundation

// bin/build-app records the repository path in Info.plist (MNProjectDir).
guard let project = Bundle.main.object(forInfoDictionaryKey: "MNProjectDir") as? String else {
    FileHandle.standardError.write("MNProjectDir missing from Info.plist; rerun bin/build-app\n".data(using: .utf8)!)
    exit(1)
}
let child = Process()
child.executableURL = URL(fileURLWithPath: project + "/.venv/bin/python")
child.arguments = ["-m", "mn.cli", "serve"]
child.currentDirectoryURL = URL(fileURLWithPath: project)
var env = ProcessInfo.processInfo.environment
env["PYTHONUNBUFFERED"] = "1"
child.environment = env

var sources: [DispatchSourceSignal] = []
for sig in [SIGTERM, SIGINT] {
    signal(sig, SIG_IGN)
    let s = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    s.setEventHandler { if child.isRunning { kill(child.processIdentifier, SIGINT) } }
    s.resume()
    sources.append(s)
}
child.terminationHandler = { p in exit(p.terminationStatus) }
do { try child.run() } catch {
    FileHandle.standardError.write("failed to start server: \(error)\n".data(using: .utf8)!)
    exit(1)
}
dispatchMain()
