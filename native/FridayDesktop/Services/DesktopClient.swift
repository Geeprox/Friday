import Foundation

struct DesktopClient {
    private static let session: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.connectionProxyDictionary = [:]
        configuration.httpShouldSetCookies = false
        configuration.urlCache = nil
        return URLSession(configuration: configuration)
    }()

    func request(_ path: String, method: String = "GET", includeARL: Bool = true) async throws -> DesktopStatus {
        let endpoint = FridayPaths.endpoint.appendingPathComponent(path)
        let url = includeARL ? endpoint : endpoint.appending(queryItems: [URLQueryItem(name: "include_arl", value: "false")])
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.timeoutInterval = method == "GET" ? 4 : 30
        request.setValue(FridayPaths.endpoint.absoluteString, forHTTPHeaderField: "Origin")
        let (data, response) = try await Self.session.data(for: request)
        guard let response = response as? HTTPURLResponse, response.statusCode == 200 else {
            throw CocoaError(.fileReadUnknown)
        }
        return try JSONDecoder().decode(DesktopStatus.self, from: data)
    }
}
