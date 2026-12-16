import Foundation

/// Something that draws itself as text.
public protocol Renderable {
    func display(width: Int) -> String
    var title: String { get }
}

/// How urgent a note is.
public enum Priority: Int {
    case low, normal, high

    func label() -> String {
        switch self {
        case .low: return "low"
        case .normal: return "normal"
        case .high: return "high"
        }
    }
}

public struct Note {
    public let id: Int
    public var title: String
    public var body: String
    public var priority: Priority = .normal

    public init(id: Int, title: String, body: String) {
        self.id = id
        self.title = title
        self.body = body
    }

    /// The first line of the body.
    public var summary: String {
        body.split(separator: "\n").first.map(String.init) ?? ""
    }

    func padded(_ text: String, to width: Int) -> String {
        text.count >= width ? text : text + String(repeating: " ", count: width - text.count)
    }
}

extension Note: Renderable {
    public func display(width: Int) -> String {
        padded("[\(priority.label())] \(title)", to: width) + "\n" + summary
    }
}

public typealias NoteID = Int
