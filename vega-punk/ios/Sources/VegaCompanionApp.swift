import SwiftUI

@main
struct VegaCompanionApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    var body: some Scene {
        WindowGroup {
            CompanionView(garmin: delegate.garmin)
                .onOpenURL { delegate.garmin.handle($0) }
        }
    }
}

@MainActor
final class AppDelegate: NSObject, UIApplicationDelegate {
    let garmin = GarminBridge()

    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        garmin.start()
        return true
    }
}

private struct CompanionView: View {
    let garmin: GarminBridge
    @State private var connection: VegaConnection?
    @State private var address = ""
    @State private var token = ""
    @State private var sessions: [VegaSession] = []
    @State private var cursor: String?
    @State private var loading = false
    @State private var message: String?

    var body: some View {
        NavigationStack {
            List {
                Section("Vega host") {
                    if let connection {
                        Text(connection.endpoint.absoluteString)
                            .font(.callout)
                            .textSelection(.enabled)
                        Button("Forget host", role: .destructive, action: forget)
                    } else {
                        TextField("https://host.tailnet.ts.net", text: $address)
                            .keyboardType(.URL)
                            .textContentType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        SecureField("Companion token", text: $token)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        Button(loading ? "Connecting…" : "Connect") { Task { await connect() } }
                            .disabled(loading || address.isEmpty || token.isEmpty)
                    }
                    if let message { Text(message).font(.footnote) }
                }
                Section("Garmin") {
                    if let name = garmin.deviceName {
                        LabeledContent(name, value: garmin.connected ? "Connected" : "Paired")
                        Button("Forget watch", role: .destructive) { garmin.forgetDevice() }
                    }
                    Button(garmin.deviceName == nil ? "Pair a watch" : "Change watch") {
                        garmin.selectDevice()
                    }
                    if let message = garmin.pairingMessage { Text(message).font(.footnote) }
                }
                if let connection {
                    Section("Sessions") {
                        if sessions.isEmpty && !loading {
                            Text("Start a run in Vega on the host, then refresh here.")
                                .foregroundStyle(.secondary)
                        }
                        ForEach(sessions) { session in
                            NavigationLink {
                                SessionView(session: session, client: VegaClient(connection: connection),
                                            garmin: garmin)
                            } label: {
                                VStack(alignment: .leading) {
                                    Text(session.title)
                                    if session.activeRunID != nil {
                                        Text("Active").font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                            }
                        }
                        if let cursor {
                            Button("Load more") { Task { await loadSessions(after: cursor) } }
                                .disabled(loading)
                        }
                    }
                }
            }
            .navigationTitle("Vega")
            .refreshable { await loadSessions() }
            .task {
                do { connection = try VegaConnection.load() }
                catch { message = error.localizedDescription }
                await loadSessions()
            }
            .toolbar {
                if connection != nil {
                    Button("Refresh", systemImage: "arrow.clockwise") {
                        Task { await loadSessions() }
                    }
                    .disabled(loading)
                }
            }
        }
    }

    private func connect() async {
        loading = true
        message = nil
        do {
            let candidate = try VegaConnection(address: address, token: token)
            let client = VegaClient(connection: candidate)
            try await client.checkConnection()
            let page = try await client.list()
            try candidate.save()
            connection = candidate
            sessions = page.sessions
            cursor = page.next_cursor
            token = ""
        } catch {
            message = error.localizedDescription
        }
        loading = false
    }

    private func forget() {
        do {
            try VegaConnection.forget()
            garmin.stopSharing()
            connection = nil
            sessions = []
            cursor = nil
            message = nil
        } catch {
            message = error.localizedDescription
        }
    }

    private func loadSessions(after cursor: String? = nil) async {
        guard let connection, !loading else { return }
        loading = true
        defer { loading = false }
        do {
            let page = try await VegaClient(connection: connection).list(cursor: cursor)
            guard !Task.isCancelled, self.connection == connection else { return }
            if cursor == nil {
                sessions = page.sessions
            } else {
                let known = Set(sessions.map(\.id))
                sessions.append(contentsOf: page.sessions.filter { !known.contains($0.id) })
            }
            self.cursor = page.next_cursor
            message = nil
        } catch {
            if !Task.isCancelled, self.connection == connection {
                message = error.localizedDescription
            }
        }
    }
}

private struct SessionView: View {
    let session: VegaSession
    let client: VegaClient
    let garmin: GarminBridge
    @Environment(\.scenePhase) private var scenePhase
    @State private var status: VegaStatus?
    @State private var refreshing = false
    @State private var sending = false
    @State private var networkMessage: String?
    @State private var answerMessage: String?
    @State private var draft = ""
    @State private var proposed: VegaAnswer?
    @State private var uncertain: VegaAnswer?
    @State private var resolvedID: String?
    @State private var confirm = false

    var body: some View {
        List {
            Section("Run") {
                if let networkMessage { Text(networkMessage).font(.footnote) }
                else if let status {
                    Text(status.question == nil ? status.run?.status.capitalized ?? "Idle"
                         : "Waiting for an answer")
                } else {
                    ProgressView()
                }
                if let answerMessage { Text(answerMessage).font(.footnote) }
                if let uncertain {
                    Button("Retry the same answer") { Task { await submit(uncertain) } }
                        .disabled(sending || refreshing)
                }
            }
            if networkMessage == nil, let status, let question = status.question,
               resolvedID != question.id, uncertain == nil {
                Section("Vega asks") {
                    Text(question.question)
                    ForEach(Array(question.options.enumerated()), id: \.offset) { _, option in
                        Button(option) { propose(option, status, question) }
                            .disabled(sending || refreshing)
                    }
                    TextField("Write your own answer", text: $draft, axis: .vertical)
                    Button("Review answer") {
                        propose(draft.trimmingCharacters(in: .whitespacesAndNewlines), status, question)
                    }
                    .disabled(sending || refreshing
                              || draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                              || draft.utf8.count > 8000)
                }
            }
            if let status, let runID = status.run?.runID, garmin.sharedRunID == runID {
                Button("Stop sharing with Garmin") { garmin.stopSharing() }
            } else if let status, status.activeRunID != nil, garmin.deviceName != nil,
                      networkMessage == nil {
                Button("Share this run with Garmin") { garmin.beginSharing(status, client: client) }
            }
        }
        .navigationTitle(session.title)
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await refresh() }
        .task(id: scenePhase) {
            guard scenePhase == .active else { return }
            while !Task.isCancelled {
                await refresh()
                try? await Task.sleep(for: .seconds(4))
            }
        }
        .confirmationDialog("Send this answer?", isPresented: $confirm, titleVisibility: .visible) {
            Button("Send") {
                if let proposed { Task { await submit(proposed) } }
            }
            Button("Cancel", role: .cancel) { proposed = nil }
        } message: {
            Text(proposed?.answer ?? "")
        }
    }

    private func propose(_ text: String, _ status: VegaStatus, _ question: VegaStatus.Question) {
        proposed = VegaAnswer(status: status, question: question, text: text, mutationID: UUID().uuidString)
        confirm = true
    }

    private func submit(_ answer: VegaAnswer) async {
        guard !sending else { return }
        sending = true
        do {
            try await client.answer(answer)
            answerMessage = "Answer sent."
            resolvedID = answer.questionID
            uncertain = nil
            draft = ""
        } catch VegaError.rejected(let kind, let message) {
            answerMessage = message
            uncertain = nil
            if ["conflict", "not_found", "instance_changed"].contains(kind ?? "") {
                resolvedID = answer.questionID
            }
        } catch {
            uncertain = answer
            answerMessage = "Couldn’t confirm delivery. Retry to check the same answer."
        }
        sending = false
        await refresh()
    }

    private func refresh() async {
        guard !refreshing, !sending else { return }
        refreshing = true
        defer { refreshing = false }
        do {
            let fresh = try await client.status(sessionID: session.id)
            guard !Task.isCancelled, !sending else { return }
            if fresh.question?.id != status?.question?.id { draft = "" }
            if let uncertain, uncertain.serverInstanceID != fresh.serverInstanceID {
                self.uncertain = nil
                answerMessage = "Vega restarted. The previous reply couldn’t be confirmed."
            }
            status = fresh
            networkMessage = nil
        } catch {
            if !Task.isCancelled { networkMessage = error.localizedDescription }
        }
    }
}
