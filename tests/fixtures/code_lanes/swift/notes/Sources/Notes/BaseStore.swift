import Foundation

/// Keeps notes in memory; a subclass decides where they last.
open class BaseStore {
    var notes: [NoteID: Note] = [:]

    public init() {}

    open func save() {
        flush()
    }

    func flush() {}

    public subscript(id: NoteID) -> Note? {
        notes[id]
    }
}
