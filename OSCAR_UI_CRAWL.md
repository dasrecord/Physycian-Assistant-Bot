# OSCAR Pro UI Crawl Notes

Read-only interface reconnaissance for building assistant-side OSCAR tools.
This records UI structure and observed navigation, not a supported OSCAR API.
No patient-specific name, chart number, health number, clinical value, login
credential, session token, or provider identifier is intentionally retained.

## Scope and safety

- Inspected the authenticated provider day sheet, the dummy patient's Master
  Record, Appointment History, Waiting List, Current eForms, and a newly opened
  telephone progress-note encounter window.
- The user supplied the test-chart context and authorized test-only work.
  Navigation and view controls were inspected; no note, demographic, billing,
  prescription, message, eForm, or other clinical data was saved or submitted.
- The Encounter view was opened through its generated incoming-encounter URL.
  It redirected to `CaseManagementEntry.do`; the note ID and appointment number
  were empty. No note content was entered. Treat this as an unsaved encounter
  window; confirm the application's persistence semantics before using this
  launch path in automation.
- OSCAR was accessed on the clinic's hosted site, not a confirmed isolated
  staging server. A dummy chart does not make billing, e-prescribing, faxing,
  messaging, or deletion safe to submit.
- Avoid collecting patient values into logs or this document. Keep identifiers
  parameterized as `{demographicNo}` and redact CSRF tokens and provider data.

## Navigation flow observed

### Patient search

- Day-sheet page: `/oscar/provider/providercontrol.jsp`
- Search field: `#kaiDemoSearch`
- Placeholder: `Enter Health Card # or Demographic Name`
- Typeahead results: `.kaiTypeaheadDropdown`, `.kaiTypeaheadRow`,
  `.kaiTypeaheadName`, `.kaiTypeaheadMeta`
- Result rows contain a display name, DOB, and HIN. Searching by name produced
  a result matching the supplied test chart; a different same-surname result
  was also present. Match on multiple identifiers and require an explicit
  selection; do not select the first result automatically.
- Numeric HIN entry returned “No results found” in this crawl, whereas typing
  the surname and selecting the row exposed the test chart. Retest numeric
  search behavior before implementing it. The user later provided the OSCAR
  search route opened by the PHN search flow:
  `/oscar/demographic/demographiccontrol.jsp?search_mode=search_hin&keyword={PHN}`.
  The assistant uses this route when a health card is supplied, then verifies
  the result against the entered name and DOB before opening its Master Record.
- Selecting a typeahead row opens a floating Master Record window in the
  clinic UI. The browser automation view did not consistently surface that
  floating window as a page; the user supplied its URL for direct inspection.
  Selenium/Playwright integrations must track popup/window handles, not just
  the current tab.

### Master Record

Parameterized route:

```text
/oscar/demographic/demographiccontrol.jsp?demographic_no={demographicNo}&displaymode=edit&dboperation=search_detail
```

The page's left-side action menu exposes:

| Area | Visible controls | Destination / notes | Crawl status |
|---|---|---|---|
| Appointments | Appointment History, Waiting List | `demographiccontrol.jsp` history view; `oscarWaitingList/SetupDisplayPatientWaitingList.do` | Opened both; history had no rows; waiting list had no rows |
| Billing | Invoice List, Check Eligibility, Create Invoice | Billing status; eligibility menu; `billing.do` new GP invoice | Not activated; may trigger financial/eligibility workflows |
| Clinical modules | Consultations, Prescriptions, E-Chart, Preventions, Tickler | Consultation request list; prescription chooser; generated `IncomingEncounter.do` link for E-Chart; prevention list; tickler list | E-Chart click did not surface its popup in the shared browser; encounter route inspected directly. Others not activated |
| Messaging | Send a Message | `oscarMessenger/SendDemoMessage.do` | Not opened/sent |
| Resources | Documents, Add Document, Attachment Manager | Document report; add mode; KAI attachment-manager route | Not activated; add mode is state-changing |
| Forms | Current eForms, Add eForm | `eform/efmpatientformlist.jsp`; `eform/efmformslistadd.jsp` | Opened Current eForms (empty); Add eForm not activated |
| Demographic utilities | Restore Demographic, Add Patient Set, Add Relation, Enrollment History | Restore, patient-set, relation, and enrollment workflows | Not activated |
| Record output | Export this Demographic, CareConnect, PDF Envelope/Label/Address Label/Chart Label, Print Label, Client Lab Label, Exit Master Record | Export/print/external integrations or close control | Not activated |
| Patient search | Search, Inactive, All | Search list filter controls | Not submitted |
| Record display | Demographic number, Edit, About | `Edit` reveals demographic form; About opens help/about page | Edit form inspected without changing fields |

The Master Record screen exposed demographic, other contacts, clinic/enrollment
status, patient type, demographic group, alerts, paper chart, contact
information, health insurance, internal providers, health-care team, patient
clinic status, and notes sections. Blank values were not copied into this map.

There were 49 visible clickable anchors/buttons/inputs in the Master Record at
the time of inventory, including search widgets and repeated PDF/export
controls. Some anchors have `href="#"` or placeholder JavaScript URLs while
their actual action is in `onclick`; use both attributes when inspecting an
element. `Edit` toggles into a POST demographic form. The form includes
demographic/contact/insurance/status fields and hidden record metadata. Do not
submit this form during read-only crawling.

### Encounter window

Observed route flow:

```text
/oscar/oscarEncounter/IncomingEncounter.do?...&demographicNo={demographicNo}&...
  -> /oscar/CaseManagementEntry.do?...&method=setUpMainEncounter&noteId=&appointmentNo=&...
```

The initial encounter was a telephone progress note. The page header includes
patient identity and next-appointment navigation. The editor contains a
textarea with `id="caseNote_note0"` and `name="caseNote_note"`, an observation
date field, and an encounter-type selector (`#encTypeSelect0_combo`). A
`CaseManagementView.do` form controls the encounter/history panels; separate
`CaseManagementEntry.do` and issue forms handle note/issue state.

The encounter page had 149 clickable anchors/buttons/inputs at inventory time.
Distinct visible labels included:

- Chart overview: patient header, `S` search-view control, Next Appt, Patient
  Portal registration, CareConnect, Help, About.
- Chart modules: Allergies, Medications, Other Meds, Risk Factors, Family
  History, Unresolved Issues, Resolved Issues, Decision Support Alerts,
  Episodes, Health Care Team, Chronic Billing, ZEISS FORUM Viewer, PACS, Free
  Drawing, Preventions (PAP, Td, Flu, COVID-19, H1N1, HIV), Tickler, Disease
  Registry, Forms, eForms, Documents, Lab Result, Messenger, Measurements, CDM
  Indicators, Health Tracker, Consultations, HRM Documents, eAAPS, eConsult.
- History/note navigation: Social History, Medical History, Ongoing Concerns,
  Reminders, Show View, Reset Filter, Search, Filter, Assign, Display Resolved
  Issues, Display Unresolved Issues, Spell Check, Show All Notes, Expand All
  Notes, Browse Notes.
- Output/workflow controls: Today, Print, Fax, Cancel, Clear (2), Add (2), Back,
  Send.
- There were 31 `+` controls and 51 unlabeled icon/image controls in this DOM
  snapshot. Many `+` actions call popup forms for allergy/medication/issue,
  decision-support, episode, health-care-team, billing, drawing, prevention,
  tickler, registry, eForm, document, messenger, consultation, and other
  modules. Their exact behavior should be mapped per icon/module before
  activation. Unlabeled icons include prevention status clear images and
  popup/section actions; they are not safe to click based only on their visual
  appearance.
- The `+` handlers referenced these route families in the live DOM (query
  values omitted): `oscarRx/showAllergy.do`, `oscarRx/choosePatient.do`,
  `CaseManagementEntry.do` (issue editing),
  `oscarEncounter/decisionSupport/guidelineAction.do`, `Episode.do`,
  `demographic/manageHealthCareTeam.jsp`, `billing.do`,
  `casemgmt/freeDrawPage.jsp`, `oscarPrevention/index.jsp`,
  `appointment/appointmentcontrol.jsp`,
  `oscarResearch/oscarDxResearch/setupDxResearch.do`,
  `eform/efmformslistadd.jsp`, `dms/documentReport.jsp`,
  `oscarMessenger/SendDemoMessage.do`, and
  `oscarEncounter/oscarConsultationRequest/ConsultationFormRequest.jsp`.
  A route being visible in a handler does not establish that opening it is
  read-only.
- Following the Allergies route opened a page titled “Edit Allergy/Adverse
  Reaction Profile”, with a search field, submit/reset controls, selectable
  allergy shortcuts, and NKDA/select/clear actions. This is not a read-only
  allergy viewer. No selection, reset, or submit control was used. Treat both
  its named allergy shortcuts and its `+` action as clinical write workflows.
- Print, Fax, Send, Add, Assign, and module `+` controls were not submitted.
  Fax/Send and billing controls can communicate externally or create records.

The labelled history/issue controls use local filtering or panel functions
(`showIssueHistory`, `showHideIssues`, `filter`, `showFilter`). This crawl did
not validate every control by activation. The Encounter window also displays a
running timer. Do not interpret it as proof that a note is saved or as a
reliable billing duration.

## Implementation notes for future tools

1. Use one authenticated browser session owner and explicitly track all opened
   windows. KAI/OSCAR opens floating windows using `window.open`; page-only
   automation can miss them.
2. Search with `#kaiDemoSearch`, wait for `.kaiTypeaheadRow`, then verify
   name/DOB/HIN as a tuple before selecting. There may be multiple plausible
   results. Handle “No results found” and numeric-search behavior explicitly.
3. Read the selected window's actual URL/title and verify the resulting
   demographic record before opening additional panels.
4. Build a per-control allowlist. Treat actions involving `Add`, `+`, `Edit`,
   `Save`, `Sign`, `Send`, `Fax`, `Print`, invoice, prescription, eligibility,
   restore, or delete as mutating/external until proven otherwise.
5. Capture UI metadata (label, element selector, destination route, popup
   behavior, confirmation state) rather than raw full-page HTML. Redact patient
   data, query identifiers, CSRF tokens, credentials, and note contents.
6. The Master Record page emitted a browser `ReferenceError` for
   `checkApptReminderSelect` on load. The hosted page also showed some missing
   static resources. This did not prevent visible-page inspection but may
   affect automation reliability.

## Focused workflow deep dives

### Prescriptions and pharmacy selection

Parameterized prescription entry point:

```text
/oscar/oscarRx/choosePatient.do?providerNo={providerNo}&demographicNo={demographicNo}
```

Observed prescription screen structure:

- The prescription screen lists active medications and has a Favorites area.
  Medication names and patient-specific medication values are intentionally
  excluded from these notes.
- Main prescription form posts to `oscarRx/searchDrug.do`; other forms target
  `oscarRx/rePrescribe.do` and `oscarRx/deleteRx.do`.
- Main controls include Search, Custom Drug, Note, Reset, Drug of Choice,
  Save And Print, Save, Cancel, and Discontinue. Do not automate Save,
  Save-and-Print, Discontinue, or Delete without a specific order and
  confirmation.
- Favorite selection invokes `useFav2`, which performs a GET/AJAX request to
  `oscarRx/useFavorite.do` and loads the selected favorite into the
  prescription workflow. It is a draft-selection action, not a confirmed
  prescription.
- The Preferred Pharmacy link opens `oscarRx/SelectPharmacy2.jsp` in a new
  window. The patient header showed no selected preferred pharmacy during this
  inspection; no pharmacy was selected.

Pharmacy selector:

- Search fields: `#pharmacySearch`, `#pharmacyCitySearch`,
  `#pharmacyPostalCodeSearch`, `#pharmacyPhoneSearch`, `#pharmacyFaxSearch`,
  `#pharmacyAddressSearch`.
- Table columns: Pharmacy Name, Address, City, Postal Code, Phone, Fax, and
  row actions.
- The selector contains separate Preferred Pharmacies and searchable pharmacy
  database tables. The database rendered roughly 1,500 rows in this session;
  count is dynamic and should not be treated as an exact permanent total.
- `Add Pharmacy` opens `ManagePharmacy2.jsp?type=Add` in an in-page lightwindow
  iframe. The form fields are Pharmacy Name, Address, City, Province, Postal
  Code, Phone 1, Phone 2, Fax, Email, Identificator, and Notes, with a Submit
  control. The form was inspected but not submitted.
- Each pharmacy database row exposes Edit and Delete. Edit opens
  `ManagePharmacy2.jsp?type=Edit&ID={pharmacyId}` in the same kind of
  lightwindow. Delete is a separate row action. Neither was activated.
- The selector's Return to RX control exits the selector. The actual click
  behavior that commits a preferred pharmacy was not tested; do not assume
  opening the selector or clicking a row is harmless. Verify the exact
  confirmation/commit step in a staging environment before automating.
- Pharmacy database cleanup is a clinic-wide shared-data change, not a
  patient-specific action. Build a review/export/duplicate-detection proposal
  first; never auto-delete or merge records.

### Encounter history mini-editors

The encounter window contains Social History, Medical History, Ongoing
Concerns, and Reminders panels. Each panel's `+` invokes the same
`showEditLink(...)` editing mechanism and loads an inline issue/note editor
using `CaseManagementEntry.do`. The section-specific issue category is passed
in the handler. Each panel has its own `divR*` container; derive it from the
heading rather than hard-code panel order.

The editor's form is `#frmIssueNotes`, posts to `CaseManagementEntry.do`, and
contains:

- Main note text area: `#noteEditTxt` (`name="value"`)
- Common issue fields: problem description, start date, resolution date, age at
  onset, procedure date, treatment, problem status, exposure detail,
  relationship, life stage, and hide-from-CPP selector
- Issue/diagnosis assignment fields and an insert-position selector
- Actions: Copy to Current Note, Annotation, Archive, Sign & Save, Exit

The editor was opened and exited without entering content. `Sign & Save`,
Archive, Copy to Current Note, issue assignment, and diagnostic assignment are
not read-only operations. `Exit` hides the editor without submission; this
close behavior was observed with no edits entered. Future automation should
distinguish composing unsaved text from saving a longitudinal issue/history
entry and from copying content into the current encounter note.

### Physician Assistant Bot review-and-save workflow

The app now prepares one encounter draft and four separate longitudinal
drafts. It extracts Social History from explicit `SHx:` / `Social History:`
content, Medical History from `PMHx:` / `Medical History:`, Ongoing Concerns
from an explicit concerns/unresolved-issues heading (or an assessment
explicitly marked ongoing, unresolved, persistent, or chronic), and Reminders
from an explicit reminder/follow-up heading or follow-up instructions in the
plan. Unsupported sections remain blank. The clinician can edit every draft
and choose which entries to save in the review dialog.

The implementation targets the observed `#kaiDemoSearch` typeahead,
`.kaiTypeaheadRow` identity metadata, Master Record E-Chart link,
`#caseNote_note0`, `#frmIssueNotes`, and `#noteEditTxt`. It requires an exact
normalized name-token match and DOB match before selecting a typeahead row;
when the bot has a health number, that must match too. It then checks that the
encounter demographic number matches the selected Master Record. Each selected history item is saved separately using its section's
nearby `showEditLink(...)` Add control and the editor's `Sign & Save` action.
If OSCAR stops mid-run, the app reports completed entries and warns if the
in-progress save may need manual verification. Do not blindly retry because
saved entries may be duplicated.

**Verification limitation:** the earlier crawl inspected these forms
read-only. The automation selectors and save-control discovery are implemented
against those observations, but the clinical save flow has not been exercised
against the hosted OSCAR instance. Verify first with the authorized test chart
and review the resulting chart entries before using this workflow clinically.

The app reports browser setup, login, search, encounter, and save stages through
the status bar. If the app-owned debug port responds but its DevTools target
list contains no page targets, the automation verifies the listening process
uses its dedicated `brave_oscar` profile, stops only that verified idle
browser, and launches a replacement. Other automation profiles are not stopped.

### Medical Results Inbox

Parameterized provider inbox entry point:

```text
/oscar/dms/inboxManage.do?method=prepareForIndexPage&providerNo={providerNo}
```

Observed Lab Reports page:

- Header actions include Preview, Search, Close, Forwarding Rules, HL7 Lab
  Upload, Doc Upload, Pending Docs, Incoming Docs, Create Lab, OLIS Search, and
  HRM Status/Upload.
- The main list is grouped by categories including All, Documents, HL7, Normal,
  Abnormal, and Unmatched, with per-patient grouping/counts. The inbox contains
  patient identities and result metadata; individual report content was not
  opened or copied into these notes.
- List columns include Health Number, Patient Name, Sex, Result Status, Date of
  Test, Order Priority, Requesting Client, Discipline, Report Status, and
  Ack #.
- Row/bulk actions include Forward and File. The page has a `ReportReassign.do`
  POST form with selection/status/provider metadata. Do not activate File or
  Forward during an exploratory crawl; they can route or finalize clinical
  documents.
- Search opens `/oscar/oscarMDS/Search.jsp` and supports patient last name,
  first name, health number, start/end date, physician (All, Unclaimed, or
  selected physician), report status (All, New, Acknowledged, Filed), and
  abnormal status (All, Abnormal Only, Normal Only). Search was inspected but
  not submitted.
- Preview was disabled until a report is selected. No row was selected, and no
  result was previewed, acknowledged, filed, or forwarded.
- Inbox header `Inbox` count and list grouping counts are live/dynamic; do not
  use them as a complete queue unless the selected provider, report status,
  abnormal filter, category, and date range are verified.

For a future non-urgent-result assistant, start with a dashboard of metadata
and queue state, not autonomous clinical interpretation or disposition.
Require an authorized clinician to review each report and explicitly approve
acknowledgement/filing. Preserve urgent/abnormal escalation and unknown
priority reports for immediate manual review; automation must not silently
mark results as reviewed or filed.

### Results inbox automation (December 2026)

A read-only structural probe (element ids, form actions and control labels;
no result content recorded) established the routes that `emr/inbox.py` uses:

- New results under the signed-in provider load from
  `dms/inboxManage.do?method=prepareForContentPage&searchProviderNo={providerNo}&status=N&page={n}&pageSize={n}&isListView=true&eOrderCategory=L&view=all`.
  Rows are `tr#labdoc_{segmentID}`; a hidden `labType*` input is `HL7` or
  `DOC`, and a hidden `patientName` input carries the inbox name. The row
  link opens `lab/CA/ALL/labDisplay.jsp?segmentID=...` (labs) or
  `dms/showDocument.jsp?segmentID=...` (documents).
- Lab viewer: result rows are `tr.NormalRes`; other `*Res` row classes are
  flagged values. Red `<font>` text on this instance is header names, not
  results. The chart number appears as `demographic_no=` in the Bill/E-Chart
  handlers.
- Document viewer: pages are PNG images from
  `dms/ManageDocument.do?method=viewDocPage&doc_no={id}&curPage={n}`
  (served with an HTML content type); the original file is
  `ManageDocument.do?method=display&doc_no={id}`. Inbox documents observed
  were scans with no PDF text layer, so the assistant OCRs the page images
  on-device (Apple Vision). `demofind{id}` is `-1` when unlinked.
- Acknowledge: each viewer has `form#acknowledgeForm_{id}` (segmentID,
  multiID, providerNo, status, labType, comment, CSRF token). OSCAR's
  Acknowledge button first checks `inboxManage.do?method=isLabLinkedToDemographic`,
  sets `status=A`, and POSTs the serialised form to `oscarMDS/UpdateStatus.do`.
  Documents are refused unless linked to a chart and saved. The assistant
  sends the same form, only for results the clinician ticked from the latest
  scan, then re-reads the New list to confirm each one left it.
- Not used: File, Forward, Msg, Tickler, Unlink, Label, Bill.

The prescription review modal (`oscarRx/ViewScript2.jsp` in
`#lightwindow_iframe`) needs an Rx session, so its Fax control was not
inspected without saving a prescription. `fax_open_prescription` acts only
when exactly one visible, enabled control labelled Fax exists, the modal shows
the expected surname, and the signature canvas is not blank; otherwise it
reports the control labels it saw and does nothing.



- Completed: day-sheet search field/typeahead discovery; Master Record route
  and visible clickable inventory; Appointment History, Waiting List, Current
  eForms navigation; demographic edit-form schema without edits; Encounter
  route, form schema, visible labelled-control inventory, and control counts;
  prescription and preferred-pharmacy form structure; four encounter-history
  editor structure; inbox list columns, search criteria, and row actions.
- Results inbox: listing, lab and document reading, and OCR verified live
  (read-only). Acknowledgement and Rx fax are implemented but were not
  exercised during development; verify the first use on a single result and
  a single prescription.
- Not yet behavior-verified: selecting/saving a preferred pharmacy; adding,
  editing, deleting, or deduplicating pharmacy database rows; medication
  selection and prescription submission; saving encounter history/reminder
  changes; inbox result preview, acknowledgement, filing, forwarding rules,
  and bulk operations; billing; patient messaging; printing/faxing; form/document
  creation; CareConnect; most encounter-module links; the remaining encounter
  `+` controls and unlabeled icons. These require a controlled staging
  environment and action-specific review before they are activated.
