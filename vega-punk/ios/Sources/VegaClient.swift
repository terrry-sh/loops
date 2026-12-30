import Foundation
import Security

struct VegaConnection: Codable, Equatable {
    let endpoint: URL
    let token: String

    init(address: String, token: String) throws {
        let address = address.trimmingCharacters(in: .whitespacesAndNewlines)
        let token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let components = URLComponents(string: address),
              components.scheme?.lowercased() == "https",
              let host = components.host?.lowercased(), host.hasSuffix(".ts.net"),
              components.user == nil, components.password == nil,
              components.query == nil, components.fragment == nil,
              ["", "/"].contains(components.percentEncodedPath),
              let url = components.url else {
            throw VegaError.connection("Enter the HTTPS .ts.net URL printed by Tailscale Serve.")
        }
        let tokenCharacters = CharacterSet(charactersIn:
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
        guard !token.isEmpty, token.count <= 128,
              token.unicodeScalars.allSatisfy(tokenCharacters.contains) else {
            throw VegaError.connection("Enter the companion token printed by Vega.")
        }
        endpoint = url
        self.token = token
    }

    static func load() throws -> Self? {
        var item: CFTypeRef?
        let query = keychainQuery.merging([
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne
        ]) { _, new in new }
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = item as? Data else {
            throw VegaError.connection("Couldn’t read the saved Vega connection.")
        }
        return try JSONDecoder().decode(Self.self, from: data)
    }

    func save() throws {
        let values: [String: Any] = [
            kSecValueData as String: try JSONEncoder().encode(self),
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        ]
        let query = Self.keychainQuery
        var status = SecItemUpdate(query as CFDictionary, values as CFDictionary)
        if status == errSecItemNotFound {
            status = SecItemAdd(query.merging(values) { _, new in new } as CFDictionary, nil)
        }
        guard status == errSecSuccess else {
            throw VegaError.connection("Couldn’t save the Vega connection to Keychain.")
        }
    }

    static func forget() throws {
        let status = SecItemDelete(keychainQuery as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw VegaError.connection("Couldn’t remove the Vega connection from Keychain.")
        }
    }

    private static var keychainQuery: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: "dev.vegapunk.companion",
            kSecAttrAccount as String: "Vega host"
        ]
    }
}

enum VegaError: LocalizedError {
    case connection(String)
    case rejected(String?, String)
    case invalidResponse

    static func invalidatesQuestion(_ kind: String?) -> Bool {
        ["conflict", "not_found", "instance_changed"].contains(kind ?? "")
    }

    var errorDescription: String? {
        switch self {
        case .connection(let message), .rejected(_, let message): message
        case .invalidResponse: "Vega returned an unexpected response."
        }
    }
}

struct VegaSession: Decodable, Identifiable {
    let sessionID: String
    let title: String
    let activeRunID: String?
    var id: String { sessionID }

    enum CodingKeys: String, CodingKey {
        case sessionID = "session_id", title, activeRunID = "active_run_id"
    }
}

struct VegaStatus: Decodable {
    let serverInstanceID: String
    let sessionID: String
    let activeRunID: String?
    let run: Run?
    let question: Question?

    struct Run: Decodable {
        let runID: String
        let status: String

        enum CodingKeys: String, CodingKey { case runID = "run_id", status }
    }

    struct Question: Decodable, Identifiable {
        let questionID: String
        let runID: String
        let question: String
        let options: [String]
        var id: String { questionID }

        enum CodingKeys: String, CodingKey {
            case questionID = "question_id", runID = "run_id", question, options
        }
    }

    enum CodingKeys: String, CodingKey {
        case serverInstanceID = "server_instance_id", sessionID = "session_id"
        case activeRunID = "active_run_id", run, question
    }
}

struct VegaAnswer: Encodable {
    let serverInstanceID: String
    let sessionID: String
    let runID: String
    let questionID: String
    let mutationID: String
    let answer: String

    init(status: VegaStatus, question: VegaStatus.Question, text: String, mutationID: String) {
        serverInstanceID = status.serverInstanceID
        sessionID = status.sessionID
        runID = question.runID
        questionID = question.questionID
        answer = text
        self.mutationID = mutationID
    }

    enum CodingKeys: String, CodingKey {
        case serverInstanceID = "server_instance_id", sessionID = "session_id"
        case runID = "run_id", questionID = "question_id", mutationID = "mutation_id", answer
    }
}

struct VegaClient {
    let connection: VegaConnection

    private static let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 6
        config.timeoutIntervalForResource = 8
        return URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: nil)
    }()

    func checkConnection() async throws {
        struct Initialized: Decodable {
            let protocol_version: Int
            let extensions: [String]
        }
        let result: Initialized = try await call("initialize", InitializeParams())
        guard result.protocol_version == 1, result.extensions.contains("vega.question") else {
            throw VegaError.connection("This Vega instance doesn’t support companion questions.")
        }
    }

    func list(cursor: String? = nil) async throws -> SessionPage {
        let params = cursor.map { ["cursor": $0] } ?? [:]
        return try await call("session/list", params)
    }

    func status(sessionID: String) async throws -> VegaStatus {
        let result: VegaStatus = try await call("session/status", ["session_id": sessionID])
        guard result.sessionID == sessionID,
              result.question == nil || result.question?.runID == result.activeRunID else {
            throw VegaError.invalidResponse
        }
        return result
    }

    func answer(_ answer: VegaAnswer) async throws {
        struct Receipt: Decodable {
            let run_id: String
            let question_id: String
        }
        let result: Receipt = try await call("run/answer_question", answer)
        guard result.run_id == answer.runID, result.question_id == answer.questionID else {
            throw VegaError.invalidResponse
        }
    }

    private func call<Params: Encodable, Result: Decodable>(
        _ method: String, _ params: Params
    ) async throws -> Result {
        let call = RPCRequest(id: UUID().uuidString, method: method, params: params)
        var request = URLRequest(url: connection.endpoint.appending(path: "v1/rpc"))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("Bearer \(connection.token)", forHTTPHeaderField: "Authorization")
        request.setValue("1", forHTTPHeaderField: "Vega-Protocol-Version")
        request.httpBody = try JSONEncoder().encode(call)
        let (data, response) = try await Self.session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw VegaError.invalidResponse }
        if http.statusCode == 401 {
            throw VegaError.connection("Vega rejected the companion token. Check the token on the host.")
        }
        guard http.statusCode == 200 else {
            throw VegaError.connection("Vega is unavailable at this address (HTTP \(http.statusCode)).")
        }
        let reply = try JSONDecoder().decode(RPCReply<Result>.self, from: data)
        guard reply.jsonrpc == "2.0", reply.id == call.id else { throw VegaError.invalidResponse }
        if let error = reply.error, reply.result == nil {
            throw VegaError.rejected(error.data?.kind, error.message)
        }
        guard let result = reply.result, reply.error == nil else { throw VegaError.invalidResponse }
        return result
    }
}

struct SessionPage: Decodable {
    let sessions: [VegaSession]
    let next_cursor: String?
}

private struct InitializeParams: Encodable {
    let supported_versions = [1]
    let client = ["name": "Vega iOS", "version": "0.1.0"]
}

private struct RPCRequest<Params: Encodable>: Encodable {
    let jsonrpc = "2.0"
    let id: String
    let method: String
    let params: Params
}

private struct RPCReply<Result: Decodable>: Decodable {
    let jsonrpc: String
    let id: String
    let result: Result?
    let error: RPCError?
}

private struct RPCError: Decodable {
    struct Details: Decodable { let kind: String }
    let message: String
    let data: Details?
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}
