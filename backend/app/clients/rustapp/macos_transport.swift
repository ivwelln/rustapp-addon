import Foundation

private struct RequestData: Decodable {
    let url: URL
    let authorization: String
    let projectID: String
    let accept: String
    let timeout: TimeInterval
}

private struct ResultHeader: Encodable {
    var status: Int? = nil
    var contentType: String? = nil
    var retryAfter: String? = nil
    var errorCode: Int? = nil
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

private func fetch(_ input: RequestData) async throws -> (ResultHeader, Data) {
    let url = input.url
    guard url.scheme == "https", url.host == "court.rustapp.io", url.port == nil,
          url.user == nil, url.password == nil else {
        throw URLError(.unsupportedURL)
    }

    let configuration = URLSessionConfiguration.ephemeral
    configuration.timeoutIntervalForRequest = input.timeout
    configuration.timeoutIntervalForResource = input.timeout
    configuration.httpShouldSetCookies = false
    configuration.urlCredentialStorage = nil
    let session = URLSession(configuration: configuration, delegate: NoRedirects(), delegateQueue: nil)
    defer { session.finishTasksAndInvalidate() }

    var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
    request.httpMethod = "GET"
    request.setValue(input.authorization, forHTTPHeaderField: "Authorization")
    request.setValue(input.projectID, forHTTPHeaderField: "project-id")
    request.setValue(input.accept, forHTTPHeaderField: "Accept")
    let (data, response) = try await session.data(for: request)
    guard let response = response as? HTTPURLResponse else {
        throw URLError(.badServerResponse)
    }
    let header = ResultHeader(
        status: response.statusCode,
        contentType: response.value(forHTTPHeaderField: "Content-Type"),
        retryAfter: response.value(forHTTPHeaderField: "Retry-After")
    )
    return (header, data)
}

private func write(_ header: ResultHeader, body: Data = Data()) throws {
    let output = FileHandle.standardOutput
    try output.write(contentsOf: JSONEncoder().encode(header))
    try output.write(contentsOf: Data([10]))
    try output.write(contentsOf: body)
}

do {
    let input = try JSONDecoder().decode(
        RequestData.self, from: FileHandle.standardInput.readDataToEndOfFile()
    )
    let (header, body) = try await fetch(input)
    try write(header, body: body)
} catch {
    try write(ResultHeader(errorCode: (error as NSError).code))
}
