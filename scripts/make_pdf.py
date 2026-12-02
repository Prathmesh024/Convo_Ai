"""
Generate professional PDF guide for Vocai Backend setup and troubleshooting.
"""

from pathlib import Path
from fpdf import FPDF
import shutil


class SetupGuidePDF(FPDF):
    def header(self):
        self.set_font("Helvetica", "B", 14)
        self.set_text_color(30, 64, 175)  # Deep Indigo / Blue
        self.cell(0, 8, "VOCAI  |  AI Voice Agent SaaS Platform", new_x="LMARGIN", new_y="NEXT")
        self.set_font("Helvetica", "", 10)
        self.set_text_color(100, 116, 139)
        self.cell(0, 5, "Local Backend Setup & Troubleshooting Guide for Frontend Developers", new_x="LMARGIN", new_y="NEXT")
        self.ln(2)
        self.set_draw_color(59, 130, 246)
        self.set_line_width(0.7)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(5)

    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(148, 163, 184)
        self.cell(0, 10, f"Page {self.page_no()} of {{nb}}   --   Vocai Platform Engineering Internal Guide", align="C")

    def section_title(self, num: str, title: str):
        self.set_fill_color(239, 246, 255)
        self.set_draw_color(191, 219, 254)
        self.set_text_color(30, 58, 138)
        self.set_font("Helvetica", "B", 11)
        self.cell(0, 7, f"  Step {num}: {title}", border=1, fill=True, new_x="LMARGIN", new_y="NEXT")
        self.ln(2)

    def code_block(self, code_text: str):
        self.set_fill_color(15, 23, 42)  # Dark slate #0f172a
        self.set_text_color(248, 250, 252)
        self.set_font("Courier", "B", 9.5)
        
        lines = code_text.strip().split("\n")
        h = max(6 * len(lines) + 4, 10)
        # Multi_cell with background
        self.multi_cell(0, 5.5, "\n" + code_text + "\n", fill=True, border=0, new_x="LMARGIN", new_y="NEXT")
        self.ln(2)

    def explanation_box(self, title: str, text: str):
        self.set_fill_color(254, 242, 242)
        self.set_draw_color(248, 113, 113)
        self.set_line_width(0.4)
        self.set_text_color(153, 27, 27)
        self.set_font("Helvetica", "B", 9.5)
        self.cell(0, 6, f"  [!] {title}", border="LTR", fill=True, new_x="LMARGIN", new_y="NEXT")
        self.set_font("Helvetica", "", 8.5)
        self.set_text_color(69, 10, 10)
        self.multi_cell(0, 4.5, "  " + text.replace("\n", "\n  "), border="LBR", fill=True, new_x="LMARGIN", new_y="NEXT")
        self.ln(3)


def build_pdf(output_path: Path):
    pdf = SetupGuidePDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.alias_nb_pages()
    pdf.add_page()

    # 1. Why previous error happened
    pdf.explanation_box(
        "Why the errors occurred in your terminal",
        "1. ModuleNotFoundError: 'app': Running 'python scripts/seed.py' restricts Python's root search path to the subfolder. Always execute via module mode: 'python -m scripts.seed'.\n"
        "2. ValidationError for Settings (7 missing fields): Git intentionally excludes the .env file for security. On a fresh clone, you MUST generate .env before running any app code."
    )

    # Step 1
    pdf.section_title("1", "Generate Local .env File")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(51, 65, 85)
    pdf.multi_cell(0, 4.5, "From your project root (Ai_Calling_SaaS), run the automated secret generator. This copies .env.example to .env and creates all required JWT, Fernet, and HMAC keys:")
    pdf.ln(1)
    pdf.code_block("python scripts/generate_env.py")

    # Step 2
    pdf.section_title("2", "Start PostgreSQL 15 (pgvector) and Redis")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(51, 65, 85)
    pdf.multi_cell(0, 4.5, "The backend stores vector embeddings in pgvector and caches live call states in Redis. If using Docker Desktop, start both containers with:")
    pdf.ln(1)
    pdf.code_block(
        "docker run -d --name vocai-postgres -p 5432:5432 -e POSTGRES_DB=vocai -e POSTGRES_USER=vocai -e POSTGRES_PASSWORD=vocai_dev_password pgvector/pgvector:pg15\n"
        "docker run -d --name vocai-redis -p 6379:6379 redis:7-alpine"
    )
    pdf.set_font("Helvetica", "I", 8.5)
    pdf.set_text_color(100, 116, 139)
    pdf.multi_cell(0, 4, "(If you run local PostgreSQL without Docker: create a database named 'vocai' and ensure your credentials match DATABASE_URL in .env)")
    pdf.ln(2)

    # Step 3
    pdf.section_title("3", "Run Database Migrations (Create Tables)")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(51, 65, 85)
    pdf.multi_cell(0, 4.5, "Build all 28 tables and pgvector vector(384) HNSW indexes in your database:")
    pdf.ln(1)
    pdf.code_block("alembic upgrade head")

    # Step 4
    pdf.section_title("4", "Seed Initial Roles and Subscription Plans")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(51, 65, 85)
    pdf.multi_cell(0, 4.5, "Populate system roles (ADMIN, MANAGER, VIEWER) and default pricing tiers (Starter, Growth, Business):")
    pdf.ln(1)
    pdf.code_block("python -m scripts.seed")

    # Step 5
    pdf.section_title("5", "Start the FastAPI Server for Frontend Development")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(51, 65, 85)
    pdf.multi_cell(0, 4.5, "Start the local web server with auto-reload enabled:")
    pdf.ln(1)
    pdf.code_block("uvicorn app.main:app --reload --port 8000")

    # Frontend Endpoints Table
    pdf.ln(2)
    pdf.set_fill_color(241, 245, 249)
    pdf.set_draw_color(203, 213, 225)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 6, "  Helpful URLs for Frontend Integration", fill=True, border=1, new_x="LMARGIN", new_y="NEXT")
    
    pdf.set_font("Helvetica", "", 8.5)
    endpoints = [
        ("Swagger UI (Interactive API Docs)", "http://localhost:8000/docs", "Inspect all routes & test request/responses"),
        ("ReDoc Documentation", "http://localhost:8000/redoc", "Full OpenAPI schemas and model specifications"),
        ("Health Check", "http://localhost:8000/health", "Verify database and Redis live status"),
        ("Auth Signup & Login", "/v1/auth/signup & /v1/auth/login", "Returns JWT tokens + sets secure HttpOnly cookies"),
    ]
    for name, url, desc in endpoints:
        pdf.set_font("Helvetica", "B", 8)
        pdf.set_text_color(30, 64, 175)
        pdf.cell(55, 5, f" {name}", border="LB")
        pdf.set_font("Courier", "", 8)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(60, 5, f" {url}", border="B")
        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(71, 85, 105)
        pdf.cell(0, 5, f" {desc}", border="RB", new_x="LMARGIN", new_y="NEXT")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(output_path))
    print(f"Successfully generated: {output_path}")


if __name__ == "__main__":
    out = Path(__file__).resolve().parent.parent / "VOCAI_BACKEND_SETUP_GUIDE.pdf"
    build_pdf(out)
