import ConnectIQ
import SwiftUI
import UIKit

@MainActor @Observable
final class GarminBridge: NSObject, IQAppMessageDelegate, IQDeviceEventDelegate {
    static let scheme = "vega-punk-ciq-5b5414fc"
    // Also set in garmin/manifest.xml.
    private static let appID = UUID(uuidString: "5b5414fc-ce75-4e58-b3b7-af5385425e8c")!
    private let sdk = ConnectIQ.sharedInstance()!
    private var device: IQDevice?
    private var app: IQApp?
    private var selecting = false
    private var relay: Relay?
    private var share: Share?

    private(set) var deviceName: String?
    private(set) var connected = false
    private(set) var pairingMessage: String?
    private(set) var sharedRunID: String?

    func start() {
        sdk.initialize(withUrlScheme: Self.scheme, uiOverrideDelegate: nil)
        if let data = UserDefaults.standard.data(forKey: "garminDevice"),
           let device = try? NSKeyedUnarchiver.unarchivedObject(ofClass: IQDevice.self, from: data) {
            register(device)
        }
    }

    func selectDevice() {
        selecting = true
        pairingMessage = nil
        sdk.showDeviceSelection()
    }

    func handle(_ url: URL) {
        guard selecting, url.scheme == Self.scheme else { return }
        selecting = false
        guard let devices = sdk.parseDeviceSelectionResponse(from: url) as? [IQDevice],
              devices.count == 1, let selected = devices.first else {
            pairingMessage = "Choose exactly one watch in Garmin Connect."
            return
        }
        guard let data = try? NSKeyedArchiver.archivedData(
            withRootObject: selected, requiringSecureCoding: true
        ) else {
            pairingMessage = "Couldn’t save this watch."
            return
        }
        UserDefaults.standard.set(data, forKey: "garminDevice")
        register(selected)
    }

    func forgetDevice() {
        selecting = false
        unregister()
        UserDefaults.standard.removeObject(forKey: "garminDevice")
    }

    private func register(_ device: IQDevice) {
        unregister()
        self.device = device
        deviceName = device.friendlyName
        app = IQApp(uuid: Self.appID, store: Self.appID, device: device)
        sdk.register(forDeviceEvents: device, delegate: self)
        if let app {
            sdk.register(forAppMessages: app, delegate: self)
        }
    }

    private func unregister() {
        stopSharing()
        if let app { sdk.unregister(forAppMessages: app, delegate: self) }
        if let device { sdk.unregister(forDeviceEvents: device, delegate: self) }
        device = nil
        app = nil
        deviceName = nil
        connected = false
    }

    nonisolated func deviceCharacteristicsDiscovered(_ device: IQDevice!) {
        let id = device?.uuid
        DispatchQueue.main.async {
            if let id, id == self.device?.uuid { self.connected = true }
        }
    }

    nonisolated func deviceStatusChanged(_ device: IQDevice!, status: IQDeviceStatus) {
        let id = device?.uuid
        DispatchQueue.main.async {
            if let id, id == self.device?.uuid, status != .connected { self.connected = false }
        }
    }

    func beginSharing(_ status: VegaStatus, client: VegaClient) {
        guard device != nil, let runID = status.activeRunID else { return }
        stopSharing()
        let share = Share(status: status, runID: runID, client: client)
        self.share = share
        sharedRunID = runID
        share.expiration = Task { [weak self, weak share] in
            try? await Task.sleep(for: .seconds(3600))
            if !Task.isCancelled, let share, self?.share === share { self?.stopSharing() }
        }
    }

    func stopSharing() {
        share?.expiration?.cancel()
        share = nil
        sharedRunID = nil
        if let relay { finish(relay) }
    }

    nonisolated func receivedMessage(_ message: Any!, from app: IQApp!) {
        guard let app, let deviceID = app.device?.uuid, let appID = app.uuid,
              let fields = message as? [String: Any], fields["v"] as? Int == 1,
              let id = fields["id"] as? String, (1...64).contains(id.utf8.count),
              let type = fields["type"] as? String else { return }
        let cardID = fields["card"] as? String
        let choice = fields["choice"] as? Int
        DispatchQueue.main.async {
            guard let target = self.app, target.uuid == appID,
                  self.device?.uuid == deviceID else { return }
            self.receive(id, type: type, cardID: cardID, choice: choice, to: target)
        }
    }

    private func receive(_ id: String, type: String, cardID: String?, choice: Int?, to app: IQApp) {
        guard let share, ContinuousClock.now < share.deadline else {
            stopSharing()
            reply(id, ["state": "not_shared"], to: app)
            return
        }
        guard relay == nil else {
            reply(id, ["state": "busy"], to: app)
            return
        }
        let relay = Relay()
        self.relay = relay
        // Keep a BLE-triggered request alive just long enough for HTTPS and the reply.
        relay.backgroundTask = UIApplication.shared.beginBackgroundTask(withName: "Vega watch reply") {
            [weak self, weak relay] in
            if let relay { self?.finish(relay) }
        }
        relay.timeout = Task { [weak self, weak relay] in
            try? await Task.sleep(for: .seconds(12))
            if !Task.isCancelled, let relay { self?.finish(relay) }
        }
        relay.request = Task { [weak self, weak relay] in
            guard let self, let relay else { return }
            let result = await handleRequest(type, cardID: cardID, choice: choice, share: share)
            guard self.relay === relay, self.share === share, !Task.isCancelled else { return }
            reply(id, result, to: app) { [weak self, weak relay] _ in
                DispatchQueue.main.async {
                    if let relay { self?.finish(relay) }
                }
            }
        }
    }

    private func finish(_ relay: Relay) {
        guard self.relay === relay else { return }
        self.relay = nil
        relay.timeout?.cancel()
        relay.request?.cancel()
        if relay.backgroundTask != .invalid {
            UIApplication.shared.endBackgroundTask(relay.backgroundTask)
        }
    }

    private func handleRequest(
        _ type: String, cardID: String?, choice: Int?, share: Share
    ) async -> [String: Any] {
        do {
            switch type {
            case "sync":
                let status = try await share.client.status(sessionID: share.sessionID)
                guard status.serverInstanceID == share.serverInstanceID else {
                    return ["state": "stale"]
                }
                guard status.activeRunID == share.runID else { return ["state": "finished"] }
                guard let question = status.question else { return ["state": "working"] }
                guard question.question.count <= 80, (2...3).contains(question.options.count),
                      question.options.allSatisfy({ $0.count <= 22 }) else {
                    return ["state": "needs_phone"]
                }
                share.card = (status, question)
                return [
                    "state": "question", "card": question.id,
                    "question": question.question, "options": question.options
                ]
            case "answer":
                guard let (status, question) = share.card, question.id == cardID,
                      let choice, question.options.indices.contains(choice) else {
                    return ["state": "stale"]
                }
                // The same choice can recover a lost receipt within this Vega process.
                try await share.client.answer(VegaAnswer(
                    status: status, question: question, text: question.options[choice],
                    mutationID: "garmin-\(question.id)-\(choice)"
                ))
                return ["state": "accepted"]
            default:
                return ["state": "stale"]
            }
        } catch VegaError.rejected(let kind, _) where
            ["conflict", "instance_changed", "not_found"].contains(kind ?? "") {
            return ["state": "stale"]
        } catch {
            return ["state": type == "answer" ? "unconfirmed" : "unavailable"]
        }
    }

    private func reply(
        _ id: String, _ fields: [String: Any], to app: IQApp,
        completion: @escaping (IQSendMessageResult) -> Void = { _ in }
    ) {
        var message = fields
        message["v"] = 1
        message["id"] = id
        sdk.sendMessage(
            message, to: app, progress: { _, _ in }, completion: completion, isTransient: true
        )
    }

    private final class Relay {
        var backgroundTask = UIBackgroundTaskIdentifier.invalid
        var timeout: Task<Void, Never>?
        var request: Task<Void, Never>?
    }

    private final class Share {
        let client: VegaClient
        let sessionID: String
        let serverInstanceID: String
        let runID: String
        let deadline = ContinuousClock.now.advanced(by: .seconds(3600))
        var expiration: Task<Void, Never>?
        var card: (VegaStatus, VegaStatus.Question)?

        init(status: VegaStatus, runID: String, client: VegaClient) {
            self.client = client
            sessionID = status.sessionID
            serverInstanceID = status.serverInstanceID
            self.runID = runID
        }
    }
}
