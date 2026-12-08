# DormFinder – System Documentation

## System Overview

DormFinder is a web-based accommodation discovery and management platform designed to help students find dormitories, boarding houses, and apartments in Minglanilla, Cebu.

The system connects students with property owners by providing property information, room availability, accommodation details, maps, messaging, and booking request management.

## User Roles and Responsibilities

### 1. Student / Boarder
- Register and log in to an account.
- Browse available properties.
- Search and filter accommodations.
- View property and individual room details.
- Save and manage favorite properties.
- Compare accommodation options.
- Send messages to property owners.
- Submit booking requests for available rooms or slots.
- Track booking request statuses.
- Manage personal profile information.
- Submit reports about listings or property owners.

### 2. Property Owner
- Register and log in as a property owner.
- Create and manage property listings.
- Add and manage individual rooms.
- Set room capacity, rental prices, and available slots.
- Upload property photos.
- Provide property amenities and house rules.
- Submit ownership verification documents.
- View and respond to student booking requests.
- Communicate with students.
- Update room availability and property information.

### 3. Administrator
- Monitor the system dashboard.
- Manage student and owner accounts.
- Review submitted property listings.
- Approve or reject property listings.
- Inspect ownership verification documents.
- Update property information when necessary.
- Archive and restore property listings.
- Monitor booking activities and reports.
- Maintain records of administrative actions.
- Manage manually recorded commission transactions if commission collection is retained.

## Property and Room Management

A property represents the entire accommodation establishment. Each property may contain multiple individual rooms.

Each room should have:
- Room number or room name.
- Room type (Private or Shared).
- Maximum occupancy.
- Monthly rental price.
- Available slots.
- Room availability status.

Students should be able to view available rooms and submit booking requests for their preferred room.

Room availability must be updated when booking requests are approved, cancelled, or otherwise completed.

## Booking Workflow

1. A student browses available accommodations.
2. The student opens a property and reviews its room information.
3. The student selects an available room or slot.
4. The student submits a booking request.
5. The property owner reviews the request.
6. The owner approves or rejects the request.
7. The system updates the room's available slots when appropriate.
8. The student can monitor the booking status.

Booking statuses must be clearly displayed to both students and property owners.

## Saved Properties

Students can save properties to their personal saved list.

Saved properties must be associated with the student's account and stored in the database.

Saved properties must remain available after logging out and logging back in, provided the property remains eligible for public display.

Each student must have an independent saved list.

## Listing Approval and Archiving

New property listings are subject to administrator review.

Administrators can approve, reject, update, archive, and restore listings.

Archived properties must not appear in public browsing or accept new booking requests.

Archiving must preserve historical records, including bookings, messages, and reviews.

Permanent deletion of property records should not be part of normal administrator operations.

## Commission Management (GCash)

DormFinder has a monthly 3% commission payment prototype for approved properties. Owners can save a GCash account name and mobile number to their owner account. These details are not verified or linked with GCash. The payment window shows a decorative, non-scannable sample QR and offers “Not yet paid” or “Pay · Prototype”. Choosing Pay records the demo payment and the admin dashboard displays the monthly record. It does not charge or transfer money.

The monthly commission is 3% of the sum of each room's monthly rent, counting each room once (not multiplied by room capacity). For example, rooms priced at ₱3,000 and ₱1,500 have ₱4,500 total monthly rent and a ₱135 commission due each billing month.

The current billing month's payment record is created when an owner or admin dashboard loads or when public listings are browsed. A listing is public and accepts bookings only after that month's prototype payment is marked paid (unless an admin has waived it). Missed, previously generated unpaid months remain available to the owner. There is no background billing scheduler or automatic recurring charge; each monthly status is a manual prototype action.
## Technology Stack

- Frontend: HTML, CSS, JavaScript.
- Backend: Python Flask.
- Database: SQLite.
- Mapping: Leaflet and OpenStreetMap.

## Project Scope and Limitations

DormFinder focuses on student accommodation discovery, room information, communication, and booking request management within Minglanilla, Cebu.

The system does not process online rental payments, security deposits, or rental agreements. Final rental arrangements are handled directly between students and property owners.

The system does not independently guarantee the legitimacy of every property or property owner. Ownership documents may be submitted for administrator review, but this does not replace independent legal verification.

## Data Integrity and Record Management

- Each property must have a unique database ID.
- Each room must belong to a specific property.
- Each booking must reference the relevant property and room.
- Each saved property must belong to a specific student account.
- Archived records must remain stored.
- Booking and message history must be preserved.
- Available room slots must not become negative.
- A student must not save the same property more than once.

## Project Team

SYNVEX

Capstone Project  
Minglanilla, Cebu, Philippines
