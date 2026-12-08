# AGENTS.md
# DormFinder – Project and Design Instructions

## 1. Project Overview

DormFinder is a Web-Based Dormitory Search and Management System developed as a capstone project by team SYNVEX.

The system helps students discover dormitories, boarding houses, and apartments in Minglanilla, Cebu.

The system has three primary user roles:

- Student / Boarder
- Property Owner
- Administrator

The existing application uses Python Flask, HTML, CSS, JavaScript, and SQLite.

## 2. Required Documentation

Before making significant changes, inspect these files:

- README.md – Project documentation and functionality.
- DESIGN.md – Visual identity and UI/UX design guidelines.
- AGENTS.md – Permanent development instructions.

Always follow the latest approved design direction.

## 3. Impeccable Design Skill

Use the installed Impeccable skill whenever the task involves frontend design, UI/UX improvements, visual reviews, or interface refinement.

Follow its official skill instructions and available commands.

Recommended workflow:

- `/impeccable init` – Establish product context.
- `/impeccable critique` – Evaluate existing interface design.
- `/impeccable shape` – Plan interface improvements before implementation.
- `/impeccable audit` – Review accessibility, responsiveness, and technical quality.
- `/impeccable polish` – Perform final design refinements.
- `/impeccable adapt` – Improve layouts across different screen sizes.

Do not execute design commands automatically when the user has only requested analysis.

Use Impeccable as a design assistant, not as permission to ignore existing project requirements.

## 4. Design Philosophy

DormFinder should look like a professional, modern accommodation discovery platform.

Design inspiration may come from Airbnb, Booking.com, and modern property management platforms.

However, do not directly copy their branding or interfaces.

The design must be:

- Modern and professional
- Clean and minimalist
- Student-friendly
- Visually consistent
- Easy to navigate
- Responsive
- Accessible
- Practical for real users

Avoid generic AI-generated website designs, excessive gradients, unnecessary animations, excessive rounded cards, and decorative elements without purpose.

## 5. Brand Identity

Maintain the DormFinder brand identity.

Preferred colors:

| Color | Hex |
|---|---|
| Dark Navy | #080F20 |
| Secondary Navy | #111B30 |
| Primary Blue | #2563EB |
| Accent Yellow | #FFC928 |
| White | #FFFFFF |
| Light Gray | #CBD5E1 |
| Border Gray | #26344D |
| Success Green | #16A34A |
| Danger Red | #DC2626 |

Use consistent typography, spacing, borders, shadows, buttons, and interactive states.

Do not introduce unrelated colors without a clear design reason.

Follow DESIGN.md for the approved visual system.

## 6. Existing Project Architecture

Current project files include:

- apy.py – Flask application and backend.
- dormfinder.db – SQLite database.
- index.html – Landing page.
- browser.html – Accommodation browsing page.
- signin.html – Sign-in page.
- signup.html – Registration page.
- student-dashboard.html – Student dashboard.
- owner-dashboard.html – Owner dashboard.
- admin-dashboard.html – Administrator dashboard.

Inspect the actual project before assuming its architecture or dependencies.

## 7. Critical System Preservation and Functional Development Rules

DormFinder already has an existing backend, frontend, and SQLite database. All development must preserve working functionality while allowing explicitly approved functional improvements.

### General Rules

1. Inspect the existing implementation before modifying anything.
2. Do not assume that a feature is missing without checking the backend, frontend, and database.
3. Preserve existing working functionality unless the user explicitly requests its modification or removal.
4. Do not replace working features with mock data or hardcoded demonstrations.
5. Do not introduce unnecessary dependencies.
6. Maintain compatibility with existing user accounts and property records.
7. Preserve existing authentication and role-based access controls.
8. Do not overwrite unrelated changes.

### Backend and Database Modifications

Backend routes, business logic, and database schemas may be modified when required by an explicitly approved functional task.

However:

1. Always create a backup before modifying the SQLite database.
2. Use safe, incremental database migrations.
3. Never reset or recreate the existing database just to implement a new feature.
4. Never delete existing user, property, booking, message, or review records.
5. Preserve foreign-key relationships and historical records.
6. Check existing records before adding new constraints.
7. Provide backward compatibility for existing data whenever possible.
8. Validate database changes using actual existing records and test data.
9. Keep database migrations repeatable and safe to run more than once.

### Property and Room Management

1. A property represents an entire accommodation establishment.
2. A property can contain multiple individual rooms.
3. Each room must belong to a property.
4. Room capacity, rental price, and available slots must be tracked.
5. Booking requests must reference the correct property and room.
6. Prevent overbooking and negative room availability.
7. Property availability must reflect its actual room availability.
8. Owners must only manage properties belonging to their own accounts.

### Saved Properties

1. Saved properties must be stored in the SQLite database.
2. Each saved property must belong to a student account.
3. Use unique property IDs instead of property names.
4. Prevent duplicate saved records for the same student and property.
5. Saved properties must persist across login and logout.
6. Different student accounts must have separate saved lists.
7. Saved properties must be loaded from the backend when the student dashboard initializes.

### Payment and Commission

1. Do not use PayMongo or online payment gateways.
2. If manual commission collection is retained, use printable assessment slips and manually verified payment records.
3. Never automatically mark a payment as paid.
4. Only authorized administrators may confirm manually received payments.
5. Preserve commission history if existing commission records are migrated or retired.
6. Do not make printing an assessment equivalent to receiving payment.

### Administrator Record Management

1. Administrators may view and update property records.
2. Administrators may approve or reject listings.
3. Administrators must archive instead of permanently deleting properties.
4. Archived properties must not appear in public browsing.
5. Administrators must be able to restore archived properties.
6. Historical bookings, reviews, messages, and related records must remain intact.
7. Record important administrative actions whenever practical.

### Functional Testing

For every functional change:

1. Test the corresponding Flask API.
2. Test the frontend interaction.
3. Test database persistence.
4. Test behavior after refreshing the page.
5. Test behavior after logging out and logging back in.
6. Test different user roles.
7. Test invalid inputs and unauthorized requests.
8. Test existing functionality that depends on modified database fields.
9. Confirm that no existing records were unintentionally modified or lost.

Never claim a feature is complete without testing it.

### Implementation Safety

- Do not reset Git history.
- Do not commit or push without user approval.
- Do not delete existing files without explicit approval.
- Do not overwrite unrelated code changes.
- Maintain database backups.
- Explain important database migrations before applying them.
- Report modified files, database changes, and test results.

## 8. Frontend Development Standards

- Reuse existing CSS and JavaScript where practical.
- Create reusable UI components when appropriate.
- Keep HTML, CSS, and JavaScript organized.
- Avoid unnecessary duplicated code.
- Use semantic HTML.
- Use consistent naming conventions.
- Maintain readable and maintainable code.
- Ensure forms have appropriate validation.
- Ensure interactive elements work correctly.
- Include loading, error, success, and empty states where appropriate.

## 9. Responsive Design

All redesigned pages must support:

- Desktop
- Laptop
- Tablet
- Mobile phone

Check navigation, property cards, forms, dashboards, tables, and maps at different screen sizes.

Avoid horizontal overflow and broken layouts.

## 10. Implementation Workflow

For every major design task:

1. Inspect the relevant existing files.
2. Understand the current functionality.
3. Review DESIGN.md.
4. Use Impeccable when relevant.
5. Explain the proposed implementation.
6. Make changes only within the approved scope.
7. Preserve existing backend and database behavior.
8. Test the affected pages and interactions.
9. Review the rendered result in the browser.
10. Fix visible layout and responsiveness issues.
11. Report the files changed and tests performed.

Do not claim that something works without testing it.

## 11. Git and Project Safety

- Do not overwrite unrelated changes.
- Do not reset or delete Git history.
- Do not commit or push without user approval.
- Preserve existing project files.
- Recommend creating a Git checkpoint before major redesigns.

## 12. Communication

The user is a BSIT student developing DormFinder as a capstone project.

Explain technical decisions in simple English.

Before major implementation changes, explain what will be modified and why.

Work one approved task at a time.

Do not redesign the entire system when the user requests only one page.

## 13. Final Objective

Transform DormFinder into a professional, production-quality accommodation discovery and management platform while preserving its existing functionalities, database, and backend architecture.

**Design quality and system stability must work together.**