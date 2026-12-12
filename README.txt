IAMS - Internship Attendance Management System

1. pip install -r requirements.txt
2. Copy .env.example to .env and set DB_PASSWORD and SUPERADMIN_PASSWORD
3. python app.py   (browser opens at http://localhost:5000, or your PORT)

First login: choose "Authority" and use the SUPERADMIN_* values from .env.
The Authority monitors the programme, creates coordinator accounts, adds previous batches,
and approves lock requests. Coordinators log in through the "Coordinator" portal and run their own batches.
