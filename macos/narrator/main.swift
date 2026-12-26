import Foundation
import FoundationModels

private struct NarratorRequest: Decodable {
    let signalType: String
    let summaryFacts: [String: String]
    let fallbackTitle: String
    let fallbackBody: String
    let toneHint: String?

    enum CodingKeys: String, CodingKey {
        case signalType = "signal_type"
        case summaryFacts = "summary_facts"
        case fallbackTitle = "fallback_title"
        case fallbackBody = "fallback_body"
        case toneHint = "tone_hint"
    }
}

private struct NarratorResponse: Encodable {
    let title: String
    let body: String
}

@Generable
private struct NotificationCopy {
    @Guide(description: "Short macOS notification title, under 32 characters, plain and unemotional, starting with 'Coin'.")
    var title: String

    @Guide(description: "One or two short plain sentences, under 150 characters. No exclamation marks, no emojis, no invented numbers.")
    var body: String
}

@main
struct CoinNarrator {
    static func main() async {
        do {
            guard SystemLanguageModel.default.isAvailable else {
                FileHandle.standardError.write(Data("Apple Foundation Model unavailable.\n".utf8))
                exit(2)
            }

            let inputData = FileHandle.standardInput.readDataToEndOfFile()
            let request = try JSONDecoder().decode(NarratorRequest.self, from: inputData)

            let sortedFacts = request.summaryFacts
                .sorted { $0.key < $1.key }
                .map { "- \($0.key): \($0.value)" }
                .joined(separator: "\n")

            let streakExtra = request.signalType == "positive_streak"
                ? "This is a positive streak. Keep it very short, simple, warm-ish yet dry (one tiny sentence)."
                : "Explain the specific driver cleanly and neutrally so the user notices why this happened."

            let instructions = """
            You write macOS notifications for Coin, a private personal spending tracker.
            Tone: casual and conversational, yet dry and unemotional.
            Rules:
            - No exclamation marks, no emojis, no cheerleading, no lecturing, no guilt.
            - Use ONLY the exact numbers and £ amounts provided in the facts below. Never invent, round differently, or omit currency symbols on £ amounts.
            - Keep title short (under 32 chars, e.g. 'Coin' or 'Coin · Going out').
            - Keep body under 150 chars.
            - \(streakExtra)
            """

            let prompt = """
            Signal type: \(request.signalType)
            Tone note: \(request.toneHint ?? "casual, conversational, dry, unemotional")
            Verified facts:
            \(sortedFacts)

            Reference phrasing (vary wording naturally, keep facts identical):
            Title: \(request.fallbackTitle)
            Body: \(request.fallbackBody)
            """

            let session = LanguageModelSession(instructions: instructions)
            let result = try await session.respond(to: prompt, generating: NotificationCopy.self)
            let payload = NarratorResponse(
                title: result.content.title.trimmingCharacters(in: .whitespacesAndNewlines),
                body: result.content.body.trimmingCharacters(in: .whitespacesAndNewlines)
            )
            let output = try JSONEncoder().encode(payload)
            FileHandle.standardOutput.write(output)
            FileHandle.standardOutput.write(Data("\n".utf8))
        } catch {
            FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }
}
