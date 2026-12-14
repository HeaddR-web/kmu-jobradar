import html
import httpx
import os
from typing import List

class TelegramBotAgent:
    """
    J.A.R.V.I.S. Telegram Notification Agent.
    Sendet hochgradig personalisierte Push-Benachrichtigungen an dein Smartphone,
    sobald ein Job-Match eine bestimmte Fit-Score-Schwelle überschreitet.
    """
    
    @classmethod
    async def send_job_alert(
        cls, 
        job_title: str, 
        company_name: str, 
        fit_score: int, 
        pros: List[str], 
        url: str
    ) -> bool:
        bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        chat_id = os.environ.get("TELEGRAM_CHAT_ID")
        
        # Lautloser Skip, falls Zugangsdaten noch nicht im Environment hinterlegt sind
        if not bot_token or not chat_id:
            print("[J.A.R.V.I.S. Telegram] Token oder Chat-ID fehlt. Überspringe Push-Alert...")
            return False
            
        api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        
        # J.A.R.V.I.S. Iron-Man Style HTML-Nachricht
        # Felder escapen, damit Sonderzeichen wie <, >, & nicht das HTML brechen
        safe_title   = html.escape(job_title)
        safe_company = html.escape(company_name)
        safe_pros    = "\n".join(f"• {html.escape(p)}" for p in pros[:3]) if pros else "• Erfüllt deine Onboarding-Kernkriterien!"
        safe_url     = html.escape(url)

        message = (
            f"🤖 <b>J.A.R.V.I.S. - Neuer Perfect Match gefunden!</b>\n\n"
            f"💼 <b>Rolle:</b> <i>{safe_title}</i>\n"
            f"🏢 <b>Firma:</b> {safe_company}\n"
            f"🎯 <b>Match-Score:</b> <code>{fit_score}%</code>\n\n"
            f"✨ <b>Highlights für dich:</b>\n"
            f"{safe_pros}\n\n"
            f"🔗 <a href='{safe_url}'>Direkt zur Stelle navigieren</a>"
        )
        
        payload = {
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
        
        async with httpx.AsyncClient(timeout=10) as client:
            try:
                response = await client.post(api_url, json=payload)
                if response.status_code == 200:
                    print(f"[J.A.R.V.I.S. Telegram] Push-Alert erfolgreich an Chat {chat_id} gesendet!")
                    return True
                else:
                    print(f"[J.A.R.V.I.S. Telegram] Fehler bei API-Antwort: {response.text}")
            except Exception as e:
                print(f"[J.A.R.V.I.S. Telegram] Verbindungsfehler: {e}")
                
        return False

# Einfacher Testlauf
if __name__ == "__main__":
    import asyncio
    async def test():
        # Setze hier temporär Testwerte ein, falls du es manuell testen willst
        # os.environ["TELEGRAM_BOT_TOKEN"] = "dein_token"
        # os.environ["TELEGRAM_CHAT_ID"] = "deine_id"
        print("Teste Telegram Agent...")
        await TelegramBotAgent.send_job_alert(
            "Senior Python & AI Engineer",
            "Stark Industries GmbH",
            95,
            ["FastAPI & Python Stack Match", "100% Homeoffice-Option", "30 Tage Urlaub"],
            "https://stark-industries.com/jobs"
        )
    asyncio.run(test())
