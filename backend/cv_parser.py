from pydantic import BaseModel, Field
from typing import List

from matching_engine import parse_locations


class UserProfileSchema(BaseModel):
    skills: List[str] = Field(default_factory=list, description="Liste von technischen und fachlichen Fähigkeiten.")
    target_roles: List[str] = Field(default_factory=list, description="Gewünschte Stellenbezeichnungen oder Rollen.")
    locations: List[str] = Field(default_factory=list, description="Wohnort oder gewünschte Arbeitsorte.")
    radius_km: int = Field(default=50, description="Maximaler Pendelradius in Kilometern.")
    languages: List[str] = Field(default_factory=list, description="Gesprochene Sprachen.")
    experience_summary: str = Field(default="", description="Kurze Zusammenfassung der Berufserfahrung.")


class CVParser:
    @classmethod
    def generate_derived_profile(cls, direction: str, city: str, radius_km: int) -> UserProfileSchema:
        dir_lower = direction.lower()

        if "it" in dir_lower or "software" in dir_lower or "developer" in dir_lower or "programm" in dir_lower or "tech" in dir_lower:
            skills = ["Python", "FastAPI", "JavaScript", "TypeScript", "React", "SQL", "Git", "Docker", "Agile", "HTML", "CSS", "Scrum", "API-Design"]
            roles = [direction, "Softwareentwickler", "Developer", "Fullstack Developer"]
            summary = f"Qualifizierter Technologie-Experte mit Fokus auf {direction} und moderne Webtechnologien."
        elif "beratung" in dir_lower or "consulting" in dir_lower or "berater" in dir_lower or "strategy" in dir_lower:
            skills = ["Consulting", "Projektmanagement", "Prozessanalyse", "Business Strategy", "KPIs", "Scrum", "Kundenberatung", "Präsentation", "Excel", "Analytisches Denken"]
            roles = [direction, "IT-Consultant", "Unternehmensberater", "Business Analyst"]
            summary = f"Analytisch starker Consultant mit Expertise in Prozessoptimierung und strategischer Beratung im Bereich {direction}."
        elif "finanz" in dir_lower or "finance" in dir_lower or "buchhalt" in dir_lower or "accounting" in dir_lower or "controlling" in dir_lower:
            skills = ["Finanzanalyse", "Buchhaltung", "Controlling", "Steuern", "Excel", "Rechnungswesen", "ERP-Systeme", "SAP", "Jahresabschluss", "Reporting"]
            roles = [direction, "Finanzanalyst", "Controller", "Buchhalter"]
            summary = f"Zahlenaffiner Finanzexperte mit fundierten Kenntnissen im Controlling und Rechnungswesen im Bereich {direction}."
        elif "marketing" in dir_lower or "vertrieb" in dir_lower or "sales" in dir_lower or "pr" in dir_lower or "content" in dir_lower:
            skills = ["Online Marketing", "SEO", "Google Analytics", "Social Media", "Content Creation", "Lead Generation", "Kundenakquise", "Sales", "B2B", "Kommunikation"]
            roles = [direction, "Marketing Manager", "Sales Manager", "Account Manager"]
            summary = f"Kreativer und kommunikationsstarker Marketing- und Vertriebsprofi mit Fokus auf {direction}."
        elif "personal" in dir_lower or "hr" in dir_lower or "recruiting" in dir_lower or "talent" in dir_lower:
            skills = ["Recruiting", "Personalwesen", "Bewerbermanagement", "Talent Acquisition", "Arbeitsrecht", "Active Sourcing", "Onboarding", "Mitarbeitergespräche"]
            roles = [direction, "HR Manager", "Recruiter", "Personalreferent"]
            summary = f"Empathischer HR-Spezialist mit Erfahrung im Recruiting und Personalmanagement im Bereich {direction}."
        else:
            skills = [direction, "Projektmanagement", "Kommunikation", "Problem-Solving", "Organisation", "MS Office", "Teamarbeit", "Kundenorientierung"]
            roles = [direction, "Experte", "Projektleiter", "Fachkraft"]
            summary = f"Vielseitige Fachkraft mit tiefgehendem Verständnis und Engagement im Bereich {direction}."

        return UserProfileSchema(
            skills=skills,
            target_roles=roles,
            locations=parse_locations(city) if city else ["Remote"],
            radius_km=radius_km,
            languages=["Deutsch", "Englisch"],
            experience_summary=summary
        )
