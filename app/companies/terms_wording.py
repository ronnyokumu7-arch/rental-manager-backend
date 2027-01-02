"""The standard company terms: what a corporate client signs once, before its first trip
(user decisions 2027-01-02: it pays upfront, answers for damage, the excess and fines, and
its staff drive). Agencies edit them under Settings, Business Policies (app/models/
tenant_policies.py, category company_terms). They never appear on a trip's own contract.

A lawyer should read these before an agency relies on them.
"""

COMPANY_TERMS = [
    ("scope", "What These Terms Cover", (
        "These terms apply to every vehicle the company hires from us for its staff, from the day they are signed. "
        "Each trip also has its own agreement with the vehicle, the dates and the person travelling. "
        "If we change these terms, the company signs the new version."
    )),
    ("hirer", "The Company Is the Hirer", (
        "For every trip booked for the company, the company is the hirer. The member of staff named on the trip "
        "is the driver or the passenger, and signs the trip's agreement only as that."
    )),
    ("approval", "Booking and Approving Trips", (
        "The company names the people who may approve trips, and tells us when they change. "
        "We may rely on an approval from any of them. If the company uses order numbers (LPO), "
        "it gives us the number before the trip starts."
    )),
    ("drivers", "Who May Drive", (
        "Only staff the company has given us, and whose ID and driving licence we have checked, may drive. "
        "The company tells us at once when someone stops working for it. "
        "Nobody else may drive, even for a short distance."
    )),
    ("payment", "Payment", (
        "The company pays for each trip, with any refundable deposit, before the vehicle is collected. "
        "We do not give credit unless we have agreed to it in writing. Charges that only show at the end of a trip, "
        "such as extra days, fuel or extra hours, are invoiced to the company and paid when it receives the invoice."
    )),
    ("damage", "Damage, Loss and Insurance", (
        "The company answers for damage to the vehicle, its loss or its theft during a trip. Where the insurance pays, "
        "the company pays the excess shown on the trip's agreement. Where the insurance does not pay, for example "
        "because someone unapproved was driving or the driver had been drinking, the company pays the full cost."
    )),
    ("fines", "Fines, Parking and Tolls", (
        "The company pays traffic fines, parking charges and tolls from the time of its trips, including those that "
        "reach us later. We may give the authorities the names of the company and the driver."
    )),
    ("accidents", "Accidents and Breakdowns", (
        "The driver or the company tells us at once about an accident, theft or breakdown, reports it to the police "
        "where the law requires it, and sends us the police abstract. Nobody admits fault or arranges repairs "
        "without our written agreement."
    )),
    ("private_trips", "Private Trips", (
        "A member of staff who hires a vehicle privately does so in their own name and pays for it themselves. "
        "The company does not answer for private trips, and we do not tell it about them."
    )),
    ("changes", "Changes and Cancellations", (
        "Our cancellation rules, shown when the trip is booked, apply to company trips too. Any refund is paid to the company."
    )),
    ("personal_data", "Personal Data", (
        "The company has told its staff that it gives us their details. We use them to run its trips and keep them safe, "
        "as Kenya's Data Protection Act requires."
    )),
    ("ending", "Ending These Terms", (
        "The company or we may end these terms in writing at any time. They still apply to trips already booked, "
        "running or not yet fully paid."
    )),
    ("which_applies", "If Two Agreements Differ", (
        "Between the company and us, these terms apply where a trip's agreement says something different."
    )),
    ("law", "Law", "The laws of Kenya apply, and the Courts of Kenya settle any disagreement."),
]
