# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Primary users are students (boarders) looking for housing near St. Cecilia's College in Minglanilla, Cebu. They discover, compare, save, and book accommodations as one continuous job—not discovery-only or booking-only.

Secondary users:
- Property owners who list and manage dormitories, rooms, and booking requests.
- Administrators who review listings, users, reports, and system operations.

## Product Purpose

DormFinder helps students find boarding houses, apartments, and dormitories near SCC, then request bookings and communicate with owners. Success means a student can evaluate real walking distance to campus, compare options, and submit a booking request without leaving the product.

## Positioning

SCC-focused accommodation discovery with actual pedestrian walking routes from each dormitory pin to St. Cecilia's College (not straight-line distance), backed by owner listing management and admin oversight in one Minglanilla-scoped platform.

## Operating Context

Students browse and filter listings, open property details (photos, amenities, rules, rooms, map + SCC walking route), save and compare dorms, message owners, submit booking requests, leave reviews, and track reports.

Owners register properties with an exact map pin, manage rooms and pricing, handle booking requests, message students, and view reviews.

Administrators manage users, property verification/archive workflows, reports, commissions/contact messages, and account oversight.

## Capabilities and Constraints

Confirmed capabilities to preserve:
- Flask + SQLite backend; HTML/CSS/JS frontends; Leaflet + OpenStreetMap maps.
- Auth and role permissions (student, owner, admin).
- Property registration/edit wizard with lat/lon pin; rooms; archive (no new permanent-delete if not already approved).
- Browse/search/filters, saved dorms, compare, bookings and status updates, messaging, reviews, reports, notifications.
- Fixed SCC destination for walking routes; cached route geometry; distance/time from the routing service (currently public OSRM foot; ORS key slot unused).
- PayMongo/GCash commission flows where already implemented.

Constraints:
- UI/UX redesign only—do not rewrite the backend, invent features, duplicate tables, or use fake property/route data.
- SCC-only school scope; no multi-school selector.
- Accessibility: best-effort readability and contrast (not a hard WCAG AA mandate).

Open decisions:
- Whether yellow `#FFC928` remains a brand accent or the identity moves to navy + blue only (undecided).

## Brand Commitments

- Product name: DormFinder.
- Place focus: Minglanilla, Cebu; fixed campus reference: St. Cecilia's College (SCC).
- Voice: simple, understandable English; student-friendly and trustworthy.
- Existing logo/mark usage in the app should remain recognizable.
- Binding redesign guidance from the product owner: modern, clean, professional, minimal, consistent across roles; dark navy sidebar dashboards; avoid overcrowded multi-card stacks; purposeful icons and property photos; subtle motion only.

## Evidence on Hand

- Live UI: `html/index.html`, `signin.html`, `signup.html`, `browser.html`, `student-dashboard.html`, `owner-dashboard.html`, `admin-dashboard.html`.
- Styles: `css/*.css` including `premium.css`, role dashboards, auth, landing.
- Backend: `apy.py` + SQLite (`database/dormfinder.db`).
- Design notes: `DESIGN.md` (incumbent guidelines; visual world may be replaced by redesign finish, not during init).
- Do not fabricate statistics, testimonials, distances, or property facts.

## Product Principles

1. Discovery and booking are one continuous student job—layouts must support both without dead ends.
2. Trust comes from real data: photos, availability, owner context, and actual SCC walking routes.
3. One visual language across student, owner, and admin—role-specific layouts, shared identity.
4. Clarity over decoration: group related information; avoid nested card stacks and redundant copy.
5. Preserve working behavior; redesign hierarchy and spacing, not product scope.
