import XCTest
@testable import Notes

final class StoreTests: XCTestCase {
    func testAddAllocatesIncreasingIDs() {
        let store = NoteStore(directory: FileManager.default.temporaryDirectory)
        let first = store.addNote(title: "a", body: "")
        let second = store.addNote(title: "b", body: "")
        XCTAssertLessThan(first.id, second.id)
    }

    func testDisplayPadsTheTitle() {
        let note = Note(id: 1, title: "x", body: "line")
        XCTAssertTrue(note.display(width: 12).hasPrefix("[normal] x"))
    }
}
