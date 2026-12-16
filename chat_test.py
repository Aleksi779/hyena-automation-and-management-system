import asyncio
import db
from ai import ask_ai


async def main():
    print("სატესტო ჩატი. გასასვლელად ჩაწერე: exit")
    print("ჩანთების კონტექსტი იტვირთება ბაზიდან...\n")

    bags = db.get_all_bags()
    context = db.bags_to_text(bags)
    print("--- AI-ს ეს მონაცემები ეძლევა ---")
    print(context)
    print("----------------------------------\n")

    history = []  # ამ ტესტში ისტორია მხოლოდ მეხსიერებაში ინახება

    while True:
        text = input("კლიენტი: ").strip()
        if text.lower() in ("exit", "quit"):
            break
        if not text:
            continue

        result = await ask_ai(context, history, text)

        if result["needs_human"] or not result["reply"]:
            print(f"ბოტი: [ჩუმდება] -> შენთან გადმოდის | მიზეზი: {result['reason']}\n")
            # რეალურ ბოტში აქ ჩატი human რეჟიმში გადადის, ტესტში უბრალოდ ვაგრძელებთ
            continue

        print(f"ბოტი: {result['reply']}\n")
        history.append({"role": "client", "content": text})
        history.append({"role": "bot", "content": result["reply"]})


asyncio.run(main())