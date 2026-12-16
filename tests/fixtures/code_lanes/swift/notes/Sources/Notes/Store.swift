import Foundation

/// A store that writes each note to a file under a directory.
public final class NoteStore: BaseStore {
    let directory: URL
    private var nextID: NoteID = 1

    public init(directory: URL) {
        self.directory = directory
        super.init()
    }

    deinit {
        save()
    }

    public func addNote(title: String, body: String) -> Note {
        let note = Note(id: allocate(), title: title, body: body)
        notes[note.id] = note
        return note
    }

    private func allocate() -> NoteID {
        defer { nextID += 1 }
        return nextID
    }

    public func lines(width: Int) -> [String] {
        notes.values.sorted { $0.id < $1.id }.map { note in note.display(width: width) }
    }

    public override func save() {
        for note in notes.values {
            persist(note)
        }
        super.save()
    }

    private func persist(_ note: Note) {
        let path = directory.appendingPathComponent("\(note.id).txt").path
        let text = note.display(width: 40)
        FileManager.default.createFile(atPath: path, contents: Data(text.utf8))
    }
}
