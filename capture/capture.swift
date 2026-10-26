// mn-capture: records system audio and microphone with ScreenCaptureKit (macOS 15+).
//
// Usage: mn-capture <out_dir> [chunk_seconds]
//   writes <out_dir>/system_NNN.m4a and <out_dir>/mic_NNN.m4a, rotating every chunk_seconds
//   (default 300) so a crash loses at most one chunk. Each chunk's start offset (seconds since
//   recording start) is appended to <out_dir>/chunks.jsonl.
//   Prints one JSON line per second to stdout with a speech score per track:
//     {"t":12,"mic":0.42,"sys":0.0,"mic_db":-38.1,"sys_db":-71.0,"mic_var":6.2,"sys_var":0.4}
//   Also appends a live 16 kHz mono 16-bit PCM stream per track to <out_dir>/<track>.live.pcm for
//   live transcription. Byte offset / 32000 = seconds since recording start (gaps are zero-padded).
// Stops cleanly on SIGINT/SIGTERM.

import AVFoundation
import Foundation
import ScreenCaptureKit

let outDir = URL(fileURLWithPath: CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : ".", isDirectory: true)
let chunkSeconds = CommandLine.arguments.count > 2 ? Double(CommandLine.arguments[2]) ?? 300 : 300
var recordingStart: CMTime? = nil  // shared clock origin for both tracks (accessed on audio queue)

func logErr(_ s: String) { FileHandle.standardError.write((s + "\n").data(using: .utf8)!) }

/// Writes one track as a series of .m4a chunks.
final class ChunkedTrack {
    let name: String
    var writer: AVAssetWriter?
    var input: AVAssetWriterInput?
    var chunkStart = CMTime.invalid
    var index = 0
    let finishing = DispatchGroup()

    init(name: String) { self.name = name }

    private func open(at pts: CMTime) {
        let url = outDir.appendingPathComponent(String(format: "%@_%03d.m4a", name, index))
        try? FileManager.default.removeItem(at: url)
        guard let w = try? AVAssetWriter(outputURL: url, fileType: .m4a) else { logErr("cannot open \(url.path)"); return }
        let i = AVAssetWriterInput(mediaType: .audio, outputSettings: [
            AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: 48000,
            AVNumberOfChannelsKey: 1, AVEncoderBitRateKey: 64000,
        ])
        i.expectsMediaDataInRealTime = true
        w.add(i)
        w.startWriting()
        w.startSession(atSourceTime: pts)
        writer = w; input = i; chunkStart = pts
        let offset = recordingStart.map { CMTimeGetSeconds(CMTimeSubtract(pts, $0)) } ?? 0
        let line = "{\"track\":\"\(name)\",\"idx\":\(index),\"file\":\"\(url.lastPathComponent)\",\"start\":\(String(format: "%.3f", offset))}\n"
        if let fh = try? FileHandle(forWritingTo: outDir.appendingPathComponent("chunks.jsonl")) {
            fh.seekToEndOfFile(); fh.write(line.data(using: .utf8)!); try? fh.close()
        }
        index += 1
    }

    private func closeCurrent() {
        guard let w = writer, let i = input else { return }
        writer = nil; input = nil
        i.markAsFinished()
        finishing.enter()
        w.finishWriting { self.finishing.leave() }
    }

    func append(_ sb: CMSampleBuffer) {
        let pts = sb.presentationTimeStamp
        if writer == nil {
            open(at: pts)
        } else if CMTimeGetSeconds(CMTimeSubtract(pts, chunkStart)) >= chunkSeconds {
            closeCurrent()
            open(at: pts)
        }
        if let i = input, i.isReadyForMoreMediaData { i.append(sb) }
    }

    func finish(_ done: @escaping () -> Void) {
        closeCurrent()
        finishing.notify(queue: .main, execute: done)
    }
}

/// Live 16 kHz mono PCM for one track, aligned to the shared recording clock.
final class LivePCM {
    static let rate = 16000.0
    let handle: FileHandle?
    var written = 0              // samples written so far (== position on the clock)
    var phase = 0.0, sum: Float = 0, n: Float = 0

    init(name: String) {
        let url = outDir.appendingPathComponent("\(name).live.pcm")
        if !FileManager.default.fileExists(atPath: url.path) { FileManager.default.createFile(atPath: url.path, contents: nil) }
        handle = try? FileHandle(forWritingTo: url)
        handle?.seekToEndOfFile()
    }

    func append(_ samples: UnsafeBufferPointer<Float>, rate: Float, pts: CMTime) {
        guard let h = handle, let origin = recordingStart else { return }
        var out: [Int16] = []
        // Pad silence if the track skipped ahead (e.g. nothing was playing), so time stays aligned.
        let expected = Int(CMTimeGetSeconds(CMTimeSubtract(pts, origin)) * LivePCM.rate)
        if expected > written + 1600 { out.append(contentsOf: repeatElement(0, count: expected - written)) }
        // Box-filter decimation to 16 kHz: cheap, and plenty for speech recognition.
        let ratio = Double(rate) / LivePCM.rate
        for x in samples {
            sum += x; n += 1; phase += 1
            if phase >= ratio {
                phase -= ratio
                out.append(Int16(max(-1, min(1, sum / n)) * 32767))
                sum = 0; n = 0
            }
        }
        written += out.count
        out.withUnsafeBufferPointer { h.write(Data(buffer: $0)) }
    }

    func close() { try? handle?.close() }
}

/// Cheap speech detector: voice-band (300-3400 Hz) energy in 20 ms frames, compared with an
/// adaptive noise floor. Speech = many frames well above the floor *and* frame-to-frame
/// variation (syllables); steady hum/fans raise the floor but don't vary, so they score low.
final class SpeechMeter {
    var hpPrevIn: Float = 0, hpPrevOut: Float = 0, lpPrev: Float = 0
    var frame: [Float] = []
    var frameDb: [Float] = []
    var noiseFloor: Float = -60
    var sampleRate: Float = 48000

    func feed(_ samples: UnsafeBufferPointer<Float>, rate: Float) {
        sampleRate = rate
        let hpA = 1 / (1 + 2 * .pi * 300 / rate)
        let lpA = (2 * .pi * 3400 / rate) / (1 + 2 * .pi * 3400 / rate)
        let frameLen = Int(rate * 0.02)
        for x in samples {
            let hp = hpA * (hpPrevOut + x - hpPrevIn)
            hpPrevIn = x; hpPrevOut = hp
            lpPrev += lpA * (hp - lpPrev)
            frame.append(lpPrev)
            if frame.count >= frameLen {
                var e: Float = 0
                for v in frame { e += v * v }
                frameDb.append(10 * log10(e / Float(frame.count) + 1e-12))
                frame.removeAll(keepingCapacity: true)
            }
        }
    }

    /// Returns (score 0..1, mean dB, dB std-dev) for frames since the last call.
    func take() -> (Float, Float, Float) {
        defer { frameDb.removeAll(keepingCapacity: true) }
        guard !frameDb.isEmpty else { return (0, -100, 0) }
        let sorted = frameDb.sorted()
        let p10 = sorted[sorted.count / 10]
        // Floor rises slowly, falls quickly.
        noiseFloor = p10 < noiseFloor ? p10 : noiseFloor + 0.05 * (p10 - noiseFloor)
        let mean = frameDb.reduce(0, +) / Float(frameDb.count)
        let variance = frameDb.reduce(0) { $0 + ($1 - mean) * ($1 - mean) } / Float(frameDb.count)
        let active = frameDb.filter { $0 > noiseFloor + 12 && $0 > -65 }.count
        return (Float(active) / Float(frameDb.count), mean, variance.squareRoot())
    }
}

func withFloatSamples(_ sb: CMSampleBuffer, _ body: (UnsafeBufferPointer<Float>, Float) -> Void) {
    guard let fmt = sb.formatDescription?.audioStreamBasicDescription else { return }
    var blockBuffer: CMBlockBuffer?
    var sizeNeeded = 0
    CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(sb, bufferListSizeNeededOut: &sizeNeeded, bufferListOut: nil,
        bufferListSize: 0, blockBufferAllocator: nil, blockBufferMemoryAllocator: nil, flags: 0, blockBufferOut: nil)
    let abl = AudioBufferList.allocate(maximumBuffers: max(1, sizeNeeded / MemoryLayout<AudioBuffer>.stride))
    defer { free(abl.unsafeMutablePointer) }
    guard CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(sb, bufferListSizeNeededOut: nil, bufferListOut: abl.unsafeMutablePointer,
        bufferListSize: sizeNeeded, blockBufferAllocator: nil, blockBufferMemoryAllocator: nil,
        flags: kCMSampleBufferFlag_AudioBufferList_Assure16ByteAlignment, blockBufferOut: &blockBuffer) == noErr,
          let first = abl.first, let data = first.mData else { return }
    let rate = Float(fmt.mSampleRate)
    let isFloat = fmt.mFormatFlags & kAudioFormatFlagIsFloat != 0
    let interleavedChannels = Int(first.mNumberChannels)
    if isFloat && fmt.mBitsPerChannel == 32 {
        let n = Int(first.mDataByteSize) / 4
        let p = data.bindMemory(to: Float.self, capacity: n)
        if interleavedChannels <= 1 {
            body(UnsafeBufferPointer(start: p, count: n), rate)
        } else {  // take channel 0 of interleaved audio
            let mono = stride(from: 0, to: n, by: interleavedChannels).map { p[$0] }
            mono.withUnsafeBufferPointer { body($0, rate) }
        }
    } else if fmt.mBitsPerChannel == 16 {
        let n = Int(first.mDataByteSize) / 2
        let p = data.bindMemory(to: Int16.self, capacity: n)
        let mono = stride(from: 0, to: n, by: max(1, interleavedChannels)).map { Float(p[$0]) / 32768 }
        mono.withUnsafeBufferPointer { body($0, rate) }
    }
}

final class Recorder: NSObject, SCStreamOutput, SCStreamDelegate {
    let system = ChunkedTrack(name: "system")
    let mic = ChunkedTrack(name: "mic")
    let sysMeter = SpeechMeter()
    let micMeter = SpeechMeter()
    let sysLive = LivePCM(name: "system")
    let micLive = LivePCM(name: "mic")
    var stream: SCStream?
    let queue = DispatchQueue(label: "mn.capture.audio")
    var ticker: DispatchSourceTimer?
    var seconds = 0

    func start() async throws {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        guard let display = content.displays.first else { throw NSError(domain: "mn", code: 1, userInfo: [NSLocalizedDescriptionKey: "no display"]) }
        let cfg = SCStreamConfiguration()
        cfg.capturesAudio = true
        cfg.captureMicrophone = true
        cfg.excludesCurrentProcessAudio = true
        cfg.sampleRate = 48000
        cfg.channelCount = 1
        cfg.width = 2  // video is required by SCStream; keep it tiny and slow
        cfg.height = 2
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: 1)
        let s = SCStream(filter: SCContentFilter(display: display, excludingWindows: []), configuration: cfg, delegate: self)
        try s.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
        try s.addStreamOutput(self, type: .microphone, sampleHandlerQueue: queue)
        try await s.startCapture()
        stream = s
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now() + 1, repeating: 1)
        t.setEventHandler { [weak self] in self?.tick() }
        t.resume()
        ticker = t
        logErr("recording")
    }

    func tick() {
        seconds += 1
        let (ms, mdb, mvar) = micMeter.take()
        let (ss, sdb, svar) = sysMeter.take()
        let line = String(format: "{\"t\":%d,\"mic\":%.3f,\"sys\":%.3f,\"mic_db\":%.1f,\"sys_db\":%.1f,\"mic_var\":%.2f,\"sys_var\":%.2f}\n",
                          seconds, ms, ss, mdb, sdb, mvar, svar)
        FileHandle.standardOutput.write(line.data(using: .utf8)!)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard sb.isValid, type == .audio || type == .microphone else { return }
        if recordingStart == nil { recordingStart = sb.presentationTimeStamp }
        if type == .audio {
            system.append(sb)
            withFloatSamples(sb) { sysMeter.feed($0, rate: $1); sysLive.append($0, rate: $1, pts: sb.presentationTimeStamp) }
        } else {
            mic.append(sb)
            withFloatSamples(sb) { micMeter.feed($0, rate: $1); micLive.append($0, rate: $1, pts: sb.presentationTimeStamp) }
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        logErr("stream stopped: \(error)")
        stop()
    }

    func stop() {
        let finish = {
            self.queue.async {
                self.ticker?.cancel()
                self.sysLive.close(); self.micLive.close()
                let g = DispatchGroup()
                g.enter(); self.system.finish { g.leave() }
                g.enter(); self.mic.finish { g.leave() }
                g.notify(queue: .main) { exit(0) }
            }
        }
        if let s = stream {
            stream = nil
            s.stopCapture { _ in finish() }
        } else {
            finish()
        }
    }
}

guard CommandLine.arguments.count >= 2 else {
    logErr("usage: mn-capture <out_dir> [chunk_seconds] | mn-capture --analyze <audio_file>")
    exit(2)
}

// Offline mode for tuning/tests: print the per-second speech scores for an audio file.
if CommandLine.arguments[1] == "--analyze", CommandLine.arguments.count == 3 {
    let file = try AVAudioFile(forReading: URL(fileURLWithPath: CommandLine.arguments[2]))
    let fmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: file.fileFormat.sampleRate, channels: 1, interleaved: false)!
    let meter = SpeechMeter()
    let perSecond = AVAudioFrameCount(file.fileFormat.sampleRate)
    let conv = AVAudioConverter(from: file.processingFormat, to: fmt)!
    var t = 0
    while file.framePosition < file.length {
        let src = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: perSecond)!
        try file.read(into: src, frameCount: perSecond)
        let dst = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: perSecond)!
        var fed = false
        conv.convert(to: dst, error: nil) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true; status.pointee = .haveData; return src
        }
        meter.feed(UnsafeBufferPointer(start: dst.floatChannelData![0], count: Int(dst.frameLength)), rate: Float(fmt.sampleRate))
        t += 1
        let (s, db, v) = meter.take()
        print(String(format: "{\"t\":%d,\"mic\":%.3f,\"sys\":0,\"mic_db\":%.1f,\"sys_db\":-100,\"mic_var\":%.2f,\"sys_var\":0}", t, s, db, v))
    }
    exit(0)
}
try FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)
let manifest = outDir.appendingPathComponent("chunks.jsonl")
if !FileManager.default.fileExists(atPath: manifest.path) {
    FileManager.default.createFile(atPath: manifest.path, contents: nil)
}

let recorder = Recorder()
var sources: [DispatchSourceSignal] = []
for sig in [SIGINT, SIGTERM] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler { recorder.stop() }
    src.resume()
    sources.append(src)
}
Task {
    do { try await recorder.start() } catch {
        logErr("failed to start: \(error)")
        exit(1)
    }
}
dispatchMain()
