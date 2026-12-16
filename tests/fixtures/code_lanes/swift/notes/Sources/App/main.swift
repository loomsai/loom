import Foundation
import Notes

let store = NoteStore(directory: URL(fileURLWithPath: CommandLine.arguments[1]))
let note = store.addNote(title: "Groceries", body: "milk\neggs")
for line in store.lines(width: 32) {
    report(line)
}
store.save()

func report(_ line: String) {
    print(line.trimmingCharacters(in: .whitespaces))
}
