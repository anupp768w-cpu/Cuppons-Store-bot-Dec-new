# Binance relay (Singapore)
1. vercel.com -> New Project -> is `binance-relay` folder ko deploy karo (vercel.json me region = sin1 / Singapore).
2. Bot ke env me: `BINANCE_API_BASE=https://<tumhara-project>.vercel.app`
3. Binance API key me IP restriction ho to "Unrestricted" rakho (Vercel ke IP badalte rehte hain), key sirf "Enable Reading" rakho.
Bot ke signed request ko relay as-is forward karta hai, isliye secret relay ko kabhi nahi milta.
