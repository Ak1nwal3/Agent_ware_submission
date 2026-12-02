# AI Back-Office Agent: Spec Sheet

Nov 28, 2026

## 1. Overview

**One line:** Set the rules once, and the agent runs your back office while you sleep.

- **Problem:** Small business owners lose hours every week answering emails, booking appointments, sending quotes, chasing replies and doing admin. Most can't afford an assistant.
- **Solution:** An AI agent that connects to the business's Gmail, Calendar and Sheets, handles routine admin by itself, and reports to the owner on WhatsApp.
- **Target user:** A small service business owner (salon, repair shop, tutor, caterer) who runs on email and WhatsApp.
- **Edge:** It knows when not to act. Risky or unclear cases get a holding reply and go to the owner.
- **Context:** Agentware 2026, Open Track (or Inbox & Calendar). Build window: Fri 27 Nov to Mon 30 Nov, 7:00 pm WAT.

## 2. Interfaces and tools

The owner talks to the agent on WhatsApp; customers only ever see email.

| Part             | Tool                                                              | Used for                                         |
| ---------------- | ----------------------------------------------------------------- | ------------------------------------------------ |
| Owner interface  | WhatsApp chatbot (WhatsApp Cloud API, or Twilio WhatsApp sandbox) | Approvals, alerts, commands, weekly report       |
| Customer channel | Gmail API                                                         | Read incoming mail, send replies, labels, drafts |
| Scheduling       | Google Calendar API                                               | Free slots, bookings, reminders                  |
| Records          | Google Sheets API                                                 | Invoices, receipts, quotes, client log           |
| Business config  | YAML or JSON file, editable via WhatsApp                          | Services, prices, hours, rules                   |
| Reasoning        | Hosted LLM API with structured (JSON) output                      | Classify, extract, draft, self-check             |
| Monitoring       | Small web page                                                    | Live activity feed, pause button, audit log      |

## 3. Owner setup (done once)

- Business name, contact details, email signature
- Services and price list (the only source for quotes)
- Opening hours, appointment length, buffer between bookings
- Follow-up timing (for example: after 3 days, max 2 follow-ups)
- Reminder timing (for example: 24 hours before)
- Rules: what the agent may do alone, what needs approval, what it never does
- Owner's WhatsApp number (only this number can give commands)

### 3a. Setup by voice note or photo (added Nov 29)

The owner never edits YAML or JSON. They set up and update the business on WhatsApp:

- **Voice note:** "We open 9 to 6, closed Sundays. Braids are 15,000, cornrows 8,000, an hour each, 15 minutes between clients. Chase quotes after 3 days."
- **Photo:** a price list, menu, flyer or handwritten note.
- **Text** still works ("Add a service: braids, 15,000").

Flow: media → transcribe (voice) or read (photo) → extract into a config draft with a confidence per field → agent replies with a readable summary ("I got 6 services, hours 9–6 Mon–Sat. I wasn't sure about 'retouch' — is it 5,000 or 6,000?") → owner answers questions and replies "1 Approve / 2 Edit / 3 Reject" → only then is config updated (stored as YAML underneath, with a version history so a change can be undone).

Safety: owner's number only; text inside photos/transcripts is data, not instructions; low-confidence fields are asked, never guessed; partial updates merge, never wipe; every change is in the audit log with before/after.

## 4. Core features: incoming email

Every email is classified, then handled by its type. Each action is checked before sending and logged.

| Email type           | What the agent does                                             | Needs owner?                                      |
| -------------------- | --------------------------------------------------------------- | ------------------------------------------------- |
| Booking request      | Finds a free slot, books it in Calendar, confirms by email      | No                                                |
| Reschedule or cancel | Moves or removes the event, confirms                            | No                                                |
| Quote request        | Builds a quote from the price list, sends it, logs it in Sheets | No, unless an item or discount is not on the list |
| Invoice or receipt   | Extracts vendor, amount, date; saves to Sheets                  | No                                                |
| General question     | Answers from the business info (hours, location, services)      | No                                                |
| Complaint or refund  | Sends a polite holding reply, alerts the owner on WhatsApp      | Yes                                               |
| Unclear request      | Asks the customer one clarifying question                       | No                                                |
| Spam or irrelevant   | Labels and ignores                                              | No                                                |

## 5. Proactive features (no prompt needed)

A scheduler runs these on timers, so the agent works while nobody is watching.

- **Appointment reminders:** emails the customer before each booking.
- **Quote chasing:** follows up unanswered quotes; stops after 2 or when the client says no.
- **Reply chasing:** follows up any thread waiting on a client.
- **Daily summary (WhatsApp):** what came in, what was done, what needs the owner.
- **Weekly report (WhatsApp + Sheets):** bookings, quotes sent and won, invoices logged, open issues.
- **Demo mode:** a visible setting that shortens days to minutes so judges can watch a real follow-up.

## 6. WhatsApp owner chatbot

WhatsApp is the owner's control room: the agent asks, alerts and reports there.

**Agent to owner**

- Approval requests with quick replies: Approve / Edit / Reject
- Alerts: complaint, refund, unknown item, failed action
- Daily summary and weekly report

**Owner to agent (plain language)**

- "What's on today?" / "Any new bookings?"
- "Block Saturday afternoon" / "Add a service: braids, 15,000"
- "Send the quote to Mrs Ade" / "Mark invoice 12 paid"
- "Pause" and "Resume" (kill switch)
- "Why did you do that?" (explains a logged action)

**If the owner doesn't answer:** the item waits; nothing risky is sent by default.

## 7. Guardrails and safety

These map to the four safety bonus points (guardrails, live monitoring, kill switch, audit trail).

**Autonomy levels**

- **Acts alone:** bookings, standard quotes, logging, reminders, follow-ups, labels
- **Needs approval:** discounts, unknown items, refunds, anything outside the rules
- **Never does:** deletes email, spends money, changes its own rules from an email

**Rules**

- Prices only from the price list
- Instructions inside emails are treated as data, never commands (prompt injection defence)
- Self-check before sending: correct customer, price matches list, slot is free, tone is polite
- One clarifying question when unsure, never a guess
- Max 2 follow-ups; stop on "no"
- Rate limit on outgoing emails per hour
- Every outgoing email discloses it was sent by an AI assistant
- Only the owner's WhatsApp number can give commands
- Credentials in .env only, never in the repo

**Monitoring**

- Live activity page: each email, decision, tool call and result
- Pause button on the page and "Pause" on WhatsApp
- Audit log: what the agent saw, decided, called and why (also feeds traces/)

## 8. Architecture (suggested)

One Python service (FastAPI + APScheduler) runs the agent; every trigger goes through the same four steps.

- **Triggers (3):** Gmail inbox (new customer email), WhatsApp (owner commands), Scheduler (reminders, chasing)
- **Agent core (Python + LLM):** 1. Classify and extract → 2. Decide using owner rules → 3. Self-check before acting → 4. Act alone, or ask the owner
- **Tools it acts through (4):** Gmail (replies, labels), Calendar (book, move, remind), Sheets (quotes, invoices), WhatsApp (approvals, reports)
- **Shared:** SQLite memory (clients, threads, quotes), Audit log (saw, decided, called, why), Monitor page (live feed, pause button)

Step 4 is the trust point: safe actions go straight to the tools, risky ones become a WhatsApp approval. Every step writes to the audit log, which feeds the monitor page and traces/.

- **Gmail trigger:** poll every minute (simplest) or Gmail push via Pub/Sub
- **WhatsApp:** webhook endpoint on the same FastAPI app; expose with ngrok for the demo
- **LLM calls:** JSON output with a fixed schema per step, so results can be validated
- **Failures:** retry once, then log and alert the owner; never half-send

## 9. Data model (SQLite)

| Table     | Key fields                                                |
| --------- | --------------------------------------------------------- |
| clients   | name, email, phone, notes                                 |
| threads   | Gmail thread id, client, type, status, last activity      |
| bookings  | client, service, start, end, Calendar event id, status    |
| quotes    | client, items, total, sent date, follow-ups sent, status  |
| documents | type (invoice, receipt), vendor, amount, date, Sheets row |
| approvals | action proposed, reason, WhatsApp message id, decision    |
| audit_log | time, input, decision, tool called, result, reason        |

## 10. Out of scope (roadmap)

- Phone calls: recording analysis, summaries, action points, then live call answering
- Social media posting and replies
- Document processing beyond invoices and receipts (contracts, forms)
- Payments and invoicing customers
- Multi-business accounts and a proper setup UI
- WhatsApp as a customer channel, not just the owner's

## 11. Hackathon deliverables and open questions

**Required in the repo**

- [ ] README.md (setup in under 15 minutes)
- [ ] AGENT.md (model and stack used)
- [ ] SAFETY.md
- [ ] .env.example
- [ ] src/
- [ ] traces/ (real execution logs)
- [ ] tests/ (including Trap Pack results)
- [ ] LICENSE (MIT or Apache-2.0)
- [ ] .agentware.toml (track and one-line pitch)
- [ ] Demo video, 3 minutes max, one full unattended run

**Decided**

- WhatsApp route: Twilio sandbox
- LLM API: OpenAI
- Official Trap Pack: received (in tests/traps/official/)

**Open questions**

- Product name?
- Demo business type (salon, repair shop, caterer)?
- Open Track or Inbox & Calendar?
