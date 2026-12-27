import Foundation
import FoundationModels

private struct NarratorRequest: Decodable {
    let signalType: String
    let summaryFacts: [String: String]
    let fallbackTitle: String?
    let fallbackBody: String?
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
    @Guide(description: "Short macOS notification title, under 28 chars, starting with 'Coin' (e.g. 'Coin' or 'Coin · Going out').")
    var title: String

    @Guide(description: "One or two clear, complete, natural sentences, under 160 chars. Spell out what is happening with spending plainly and give a simple suggestion, with no cryptic shorthand. Light on numbers (0 to 1 max). No exclamation marks, no emojis.")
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

            let keyLabels: [String: String] = [
                "day": "Day",
                "spent_wtd": "Spent so far",
                "weekly_target": "Weekly limit",
                "over_by": "Over limit by",
                "remaining": "Left for the week",
                "days_left": "Days left",
                "projected_week": "On pace for",
                "usual_by_day": "Usual by this day",
                "usual_weekend": "Usual weekend spend",
                "usual_weekly": "Usual weekly spend",
                "main_driver_category": "Main area",
                "main_driver_merchant": "Main place",
                "category": "Area",
                "category_wtd": "Area spend this week",
                "largest_amount": "Biggest purchase",
                "largest_category": "Biggest purchase area",
                "largest_merchant": "Biggest purchase place",
                "everyday_spend": "Other everyday spend",
                "small_tx_count": "Small purchases since Monday",
                "usual_small_tx_count": "Usual small purchases",
                "small_tx_total": "Small purchases total",
                "merchant": "Place",
                "visits": "Visits this week",
                "merchant_total": "Spent there this week",
                "visits_30d": "Visits this month",
                "total_30d": "Spent there this month",
            ]
            let sortedFacts = request.summaryFacts
                .sorted { $0.key < $1.key }
                .map { "- \(keyLabels[$0.key] ?? $0.key.replacingOccurrences(of: "_", with: " ")): \($0.value)" }
                .joined(separator: "\n")

            let instructions: String
            if request.signalType == "positive_streak" {
                instructions = """
                You write macOS notifications for Coin, a private personal spending tracker.
                The user stayed under their weekly spending target or usual spend for multiple weeks in a row.
                Write one clear, complete, calm sentence (under 95 chars) stating plainly that they have stayed under their spending limit for that many weeks running.
                Casual, conversational, dry, unemotional. No cryptic fragments. Never say 'baseline' or 'line'. No exclamation marks, no emojis, no advice to cut back.
                Title must be 'Coin'.
                """
            } else {
                let signalGuidance: String
                switch request.signalType {
                case "weekly_pace":
                    signalGuidance = "Say plainly that spending is running high or over the weekly limit because of the main driver in Facts, and suggest cutting back on everyday spending for the rest of the week. Do NOT tell them to avoid or skip that same place again, because it may be a one-off outing."
                case "category_outlier":
                    signalGuidance = "State clearly which area took up a large share of this week's spending using Facts, and suggest keeping everyday spending low for the rest of the week. Do NOT tell them to stop going to or skip that same type of outing again."
                case "one_off_vs_habit":
                    signalGuidance = "Explain clearly that spending looks high this week only because of the single purchase named in Facts, that everyday spending is fine, and suggest keeping the rest of the week light. Do NOT tell them to skip or avoid that place again."
                case "small_spend_frequency":
                    signalGuidance = "State clearly that lots of small purchases since Monday are adding up, and suggest pausing quick buys for a couple of days. Do NOT name any area or place."
                case "repeat_merchant":
                    signalGuidance = "State clearly that they have spent at the exact place in Facts several times already this week, and suggest skipping the next stop."
                case "weekend_headroom":
                    signalGuidance = "Explain plainly what drove this week's spending and that there is not much room left before the weekend, suggesting keeping weekend spending light in general. Do NOT tell them to avoid that same place again."
                case "new_habit":
                    signalGuidance = "State clearly that they have started spending regularly at the exact new place in Facts this month, and ask casually if they want that to become a habit."
                default:
                    signalGuidance = "State plainly what is happening with their spending using Facts and suggest cutting back on everyday spending for the rest of the week."
                }

                instructions = """
                You write macOS notifications for Coin, a private personal spending tracker.
                Voice: casual, clear, conversational, yet dry and unemotional — like a calm, direct friend. Never a spreadsheet, never a cheerleader.

                Rules:
                - Write 1–2 complete, natural, self-contained sentences (under 160 chars) so the reader immediately understands what the notification is about without guessing or inferring.
                - Do NOT write cryptic fragments, vague hints, or shorthand (avoid phrases like 'might be time for a quieter one' or 'streak noted'). Say explicitly what is happening with spending and what to do.
                - Do NOT dump stats, percentages, or lists of numbers. Use 0 to 1 number total (skip percentages entirely).
                - ONLY mention areas, places, or facts that explicitly appear in Facts below. NEVER invent an area (like groceries, dining, meals, or coffee) if it is not in Facts.
                - Write natural everyday English. Never use the words 'vendor', 'merchant', 'category', 'baseline', or 'bill', and never output underscores.
                - No exclamation marks, no emojis, no guilt, no lecturing, no hype.
                - If you mention any £ amount, it MUST appear verbatim in Facts. Never invent or recalculate a number.
                - Title: short, under 28 chars, starting with 'Coin'.
                - \(signalGuidance)
                """
            }

            let prompt = """
            Signal type: \(request.signalType)
            Tone: \(request.toneHint ?? "casual, conversational, dry, unemotional")
            Facts:
            \(sortedFacts)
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
