# 🍽️ BookMyTable

A full-stack restaurant table booking platform designed to make restaurant discovery and table reservations easier.

BookMyTable connects customers with restaurants through an interactive booking experience, with payment integration, real-time updates, and role-based access.

## ✨ Features

- **Restaurant Discovery:** Explore restaurants and their available information.
- **Table Booking:** Book restaurant tables through the application.
- **Authentication:** Secure user authentication and role-based access.
- **Phone Verification:** Phone verification before booking.
- **Online Payments:** Razorpay payment integration.
- **Payment Verification:** Server-side payment verification with Razorpay webhooks.
- **Real-Time Updates:** Socket.IO integration for real-time booking and table-lock updates.
- **Booking Management:** Manage and track restaurant bookings.
- **Notifications:** Booking-related email notifications.
- **Admin Management:** Dedicated administration functionality.

## 🛠️ Tech Stack

**Frontend**
- React.js
- Vite
- Tailwind CSS
- TanStack Query
- Framer Motion
- GSAP

**Backend**
- Node.js
- Express.js
- MongoDB
- Socket.IO
- JWT Authentication

**Integrations & Tools**
- Razorpay
- SMTP / Nodemailer
- Git & GitHub

## 🔐 Booking & Payment Flow

1. User selects a restaurant and available table.
2. The backend validates booking eligibility and availability.
3. A temporary booking hold helps prevent conflicting reservations.
4. The user proceeds with Razorpay payment.
5. The backend verifies payment using server-side verification and webhook events.
6. The booking is confirmed after successful verification.
7. The application updates booking information and sends notifications.

## 🏗️ Architecture

The application uses a backend-driven approach for important business operations, including authentication, booking validation, and payment verification.

Real-time communication is handled through Socket.IO, while MongoDB stores application data.

## ⚙️ Getting Started

Clone the repository:

```bash
git clone https://github.com/rahulSingh6-9/BookMyTable.git
cd BookMyTable
```

Install dependencies in the relevant frontend and backend directories using their package managers.

Configure the required environment variables using the project's existing environment configuration or `.env.example` files.

Start the frontend and backend using the scripts defined in their respective `package.json` files.

## 🔑 Environment Configuration

Configure the credentials required by the application, such as:

- MongoDB connection
- JWT authentication
- Razorpay integration
- SMTP email service
- Frontend and backend URLs

Never commit actual secrets or production credentials.

## 🔗 Project

**GitHub:** https://github.com/rahulSingh6-9/BookMyTable

**Live Demo:** https://book-my-table-tau.vercel.app/

---

Built with curiosity, persistence, and a focus on real-world application development.

**Developed by Rahul Singh**
