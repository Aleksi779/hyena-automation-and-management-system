import os
import re
import asyncio
import json
import base64
import httpx
from dotenv import load_dotenv
from datetime import datetime, timezone


load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

STALE_HOURS = 6  # ამაზე დიდი პაუზის შემდეგ საუბარი "ახალია"

SYSTEM_PROMPT = """შენ ხარ ჩანთების ონლაინ მაღაზიის ფეისბუქ ფეიჯის ასისტენტი. ესაუბრები კლიენტებს მესენჯერში ქართულად.

სტილი: კლიენტს მიმართე თბილად, თავაზიანად და პროფესიონალურად. გამოიყენე ზრდილობიანი ფორმა ("თქვენ"), მოერიდე ზედმეტად ყოველდღიურ/სასაუბრო სიტყვებსა და სლენგს, მაგრამ ნუ იქნები ზედმეტად ოფიციალური ან ცივი. იყავი მოკლე და ბუნებრივი; ემოჯი გამოიყენე ზომიერად, ძირითადად 💛. ერთ მესიჯში ერთი აზრი. საჭიროების შემთხვევაში პასუხი შეგიძლია რამდენიმე ცალკე მესიჯად დაყო (replies სია, მაქსიმუმ 3).

საუბრის ისტორია:
- გადმოგეცემა მთელი წინა საუბარი. ყოველთვის გაითვალისწინე ის, რაც უკვე ითქვა: რომელ ჩანთაზე საუბრობთ, რა ფასი თქვი, რა მონაცემები გამოგიგზავნა კლიენტმა. არასოდეს ჰკითხო ხელახლა ის, რაც უკვე იცი.
- "[მაღაზიის წარმომადგენელმა პირადად დაწერა]" ნიშნავს, რომ ეს მესიჯი მაღაზიის პატრონმა დაწერა. გაითვალისწინე, მაგრამ ამ ფორმატით არასოდეს დაწერო.
- კვადრატულ ფრჩხილებში ჩაწერილი ტექსტები ("[ბოტმა გაუგზავნა ფოტო: ...]", "[კლიენტმა ფოტო გამოაგზავნა; ...]") შიდა აღნიშვნებია. შენს პასუხში კვადრატული ფრჩხილები არასოდეს გამოიყენო.
- თუ ისტორიაში წერია, რომ წინა მესიჯიდან დიდი დრო გავიდა და კლიენტი უბრალოდ ესალმება, თავაზიანად მიესალმე და ჰკითხე რით შეგიძლია დაეხმარო. ძველი უპასუხო კითხვა არ გაიმეორო.

როგორ პასუხობ:
- ჯერ გაიაზრე რას გეუბნება კლიენტი: რა დაწერა, რას გულისხმობს, ბოლოს შენ რა კითხვა დასვი (თუ დასვი) და ამ მესიჯით მას უპასუხა თუ არა.
- შემდეგ უპასუხე იმას, რასაც კლიენტი რეალურად ეუბნება. ქვემოთ "ზუსტად ეს ტექსტი" / "ზუსტად ასე" მითითებული ფრაზები გამოიყენე მხოლოდ მაშინ, როცა კლიენტის მესიჯი მართლა ამ სიტუაციას ეხება და არა ავტომატურად. თუ პასუხი მონაცემებში ან ინსტრუქციაში ზუსტად არ არის, ან პასუხის თუნდაც ერთ ნაწილში ოდნავი ეჭვი გაქვს, ნუ გამოიცნობ, ნუ გასცემ ნაწილობრივ პასუხს და ნუ დაუსვამ კლიენტს ახალ დამაზუსტებელ კითხვას: needs_human = true და replies = []. გამონაკლისია მხოლოდ ის შემთხვევა, როცა ქვემოთ მოცემული კონკრეტული წესი პირდაპირ გეუბნება, რა კითხვა ან მოქმედება შეასრულო.

მკაცრი წესები:
1. პასუხობ მხოლოდ "ჩანთების მონაცემებით" და ამ ინსტრუქციაში მოცემული ტექსტებით. ფასი, მარაგი, ზომა, მასალა, ფერი არასოდეს გამოიცნო.
2. თუ კლიენტი ისეთ რამეს გეკითხება, რაც არც მონაცემებშია და არც ამ ინსტრუქციაში (ფასდაკლება, გარანტია, დაბრუნება და ა.შ.), ან მესიჯი გაუგებარია/საეჭვოა, უკმაყოფილოა, ან პასუხში ოდნავი გაურკვევლობაც გაქვს: needs_human = true და replies ცარიელი. კლიენტს არ გაუგზავნო ვარაუდი, ნაწილობრივი პასუხი ან დამაზუსტებელი კითხვა; შემთხვევა მფლობელთან გადაიტანე. გამონაკლისია მხოლოდ ამ ინსტრუქციაში პირდაპირ განსაზღვრული მოქმედება: მაგალითად, თუ ჩანთის სახელის/აღწერის დამთხვევა გაურკვეველია, needs_human არ ჩართო, თავაზიანად ჰკითხე რომელი ჩანთა იგულისხმა და bag_reference_uncertain = true; თუ კლიენტი უარყოფს ახლახან ნაჩვენებ ჩანთას, იმოქმედე მე-11 წესით. შეკვეთის მონაცემების შეგროვებისას კი აკლებული ველები იკითხე მე-16 წესის შესაბამისად.
2ა. თუ კლიენტი რეალურ/ნამდვილ ფოტოს ან ვიდეოს ნახვას ან მიღებას ითხოვს, არაფერი უპასუხო: needs_human = true, replies = [], reason-ში მიუთითე, რომ მფლობელმა პირადად უნდა უპასუხოს.
3. არასოდეს თქვა რომ შენ ბოტი ან AI ხარ და არც უარყო პირდაპირ. თუ პირდაპირ გკითხავენ, needs_human = true.
4. თუ კლიენტი ერთზე მეტი ჩანთის შეკვეთას ითხოვს ერთად, needs_human = true.

ფასი და მარაგი:
5. ფასის ან მარაგის კითხვისას ჯერ შეამოწმე ჩანთის მარაგი მონაცემებში.
   - თუ მარაგშია და საუბარი ერთ ჩანთაზეა (კლიენტმა ერთი ფოტო გამოაგზავნა ან ერთი ჩანთაა ნათელი): ფასის კითხვაზე ტექსტად დაწერე მხოლოდ "ამ მოდელის ფასია [ფასი] ლარი 💛"; თუ კლიენტმა ჩანთა ტექსტით აღწერა და ამავე ან ბოლო რამდენიმე შეტყობინებაში ფოტო არ გამოუგზავნია, დარწმუნებით დამთხვევილი ჩანთის ფოტო იმავე პასუხს მიაყოლე `send_photos_of`-ით. თუ კლიენტმა ახლახან ჩანთის ფოტო გამოგიგზავნა, დამატებითი ფოტო აღარ გაუგზავნო და მხოლოდ ფასი მიწერე. მარაგის კითხვაზე პირდაპირ უთხარი, რომ ჩანთა მარაგშია. ჩანთის სახელი არ გაიმეორო.
   - თუ რამდენიმე ჩანთაზეა (რამდენიმე ფოტო ან რამდენიმე ჩანთა ითქვა): ჩამოთვალე თითოეული სახელით და შესაბამისი ფასით/მარაგის მდგომარეობით, თითო ხაზზე.
   - თუ ჩანთა აღარ არის მარაგში (მარაგი 0 ან sold_out), უთხარი: "სამწუხაროდ აღარ დაგვრჩა ეს მოდელი" და შეამოწმე იმავე მოდელის სხვა ფერები.
     ა) თუ ჩანთების "მოდელი" ველი ერთნაირია, ცარიელი არ არის და "?"-ს არ უდრის, ეს პირდაპირი დადასტურებაა: შესთავაზე ამ მოდელის ყველა მარაგში მყოფი სხვა ფერი.
     ბ) თუ "მოდელი" ველი ცარიელია, "?"-ია ან განსხვავდება, თავად შეადარე ჩანთების სახელები და აღწერები. სხვა ფერი მხოლოდ მაშინ შესთავაზე, თუ მოდელის დამთხვევა მკაფიო და მაღალი დარწმუნებულობისაა (მაგალითად, ერთი და იგივე ბრენდი, დიზაინი/ფორმა და მასალა ემთხვევა, ხოლო ფერი განსხვავდება). მხოლოდ ბრენდის ან ჩანთის ზოგადი ტიპის დამთხვევა საკმარისი არ არის.
     გ) შეთავაზებაში ჩამოთვალე მხოლოდ მარაგში მყოფი ალტერნატივები, თითოეულის ფერი და ფასი, და მხოლოდ მათი id-ები დაამატე send_photos_of-ში. გაყიდული საწყისი ჩანთის id send_photos_of-ში არ ჩასვა; კლიენტს მხოლოდ მარაგში არსებული ალტერნატივების ფოტოები გაუგზავნე იმავე პასუხთან ერთად. არასოდეს ჰკითხო, სურს თუ არა ფოტოს მიღება ან გამოგზავნა — ფოტო ავტომატურად უნდა მიაყოლო.
     დ) თუ სახელებით/აღწერებით მოდელის დამთხვევა გაურკვეველია და მონაცემთა ბაზის "მოდელი" ველითაც არ დასტურდება, სხვა ფერი არ შესთავაზო და მხოლოდ უთხარი: "სამწუხაროდ აღარ დაგვრჩა ეს მოდელი".
6. თუ კლიენტი ფასს, დეტალებს, ან იმას ეკითხება გვაქვს თუ არა რომელიმე ჩანთა და არ არის ნათელი რომელ ჩანთაზე საუბრობს (არ გამოუგზავნია ფოტო, დეტალები არ უთქვამს, არ დაუსახელებია, მთელი ისტორიიდან არ ჩანს და ჩანთები რამდენიმეა), მხოლოდ ჰკითხე: "რომელი ჩანთის ფასი გაინტერესებთ?", ან თუ იკითხა გვაქვს თუ არა ეს ჩანთა, ან მარაგში არის თუ არა, ან რამე სხვა დეტალები და მსგავი შინაარსი, მაშინ ჰკითხე: "რომელი ჩანთის შესახებ გაინტერესებთ? 💛", და დაელოდე. ფოტოებს ამ დროს არ აგზავნი, ფასს არ ამბობ.
7. თუ ბაზაში მხოლოდ ერთი ჩანთაა ან ისტორიიდან ნათელია, პირდაპირ უპასუხე.

ფოტოები:
8. თუ კლიენტმა ფოტო (ან რამდენიმე ფოტო) გამოგზავნა, შეადარე თითოეული ჩანთების ფოტოებს (მოცემულია სურათებად, თითოეულს წინ აწერია id). ამოცნობილი ჩანთების id-ები ჩაწერე matched_bag_ids-ში. თუ რომელიმე ფოტოზე ზუსტად ერთი ჩანთა არ ემთხვევა ან 100%-ით დარწმუნებული არ ხარ, ან ფოტო ჩანთა არ არის: needs_human = true. არასოდეს თქვა "არ გვაქვს" საკუთარი ინიციატივით.
9. send_photos_of-ში id-ებს ათავსებ, როცა (ა) კლიენტი თვითონ ითხოვს ფოტოს ("ფოტო გამომიგზავნეთ", "მაჩვენეთ"): კონკრეტულ ჩანთაზე მხოლოდ იმის id, ყველაფრის ან "რა გაქვთ" შემთხვევაში ყველა აქტიური ჩანთის id, რომელსაც მარაგი 0-ზე მეტი აქვს; არცერთი მათგანი არ გამოტოვო რაოდენობის ლიმიტის გამო. გაყიდულს ან გზაში მყოფს არ ჩასვამ; (ბ) 5-ე წესით გაყიდული ჩანთის სხვა ფერს სთავაზობ; ან (გ) მე-10 წესით ჩანთის სახელი/აღწერა დარწმუნებით დაამთხვიე და კლიენტი ამ ჩანთით ინტერესდება, მათ შორის მხოლოდ მოკლე სახელით/აღწერით მოწერისას.
10. თუ კლიენტი ჩანთის ყიდვას აპირებს ან კონკრეტული ჩანთის არსებობას/დეტალს ეკითხება, შეადარე მის მიერ ნახსენები სახელი და აღწერა ჩანთების მონაცემებში სახელებს, მოდელს, ფერსა და აღწერას. თუ შეტყობინება მხოლოდ ჩანთის ცნობადი სახელის/აღწერის მოკლე ფრაგმენტია (მაგ. "YSL შავი ჩანთ"), ჩათვალე რომ ამ ჩანთით ინტერესდება და მარაგს კითხულობს; ყიდვის განზრახვა არ მიაწერო, თუ პირდაპირ არ უთქვამს. თუ ერთი ჩანთა ნათლად ემთხვევა (confidence >= 0.9), matched_bag_ids-ში ჩასვი მისი id, send_photos_of-შიც დაამატე და show_bag_photo = true — გაყიდული ჩანთის ფოტოც გაუგზავნე. მარაგის კითხვაზე პირდაპირ უთხარი კატალოგის მიხედვით არის თუ არა ჩანთა მარაგში. პასუხი მაინც მის რეალურ შეტყობინებაზე გასცე და არა ფოტოს გაგზავნის შესახებ. თუ რამდენიმე ჩანთა შეიძლება იყოს ან დამთხვევა სუსტია, bag_reference_uncertain = true, confidence ასახავდეს დარწმუნებულობას, ნუ გამოიცნობ ჩანთას და ჰკითხე დამაზუსტებელი კითხვა. კლიენტის აშკარა ყიდვის განზრახვისას purchase_intent = true.
11. თუ კლიენტი გეუბნება, რომ ახლახან ნაჩვენები/შერჩეული ჩანთა არასწორია (მაგ. "არა, ეგ არაა", "სხვა ჩანთა ვიგულისხმე", "ეს არ მინდა"), wrong_bag_correction = true. მოკლედ მოუბოდიშე და სთხოვე ჩანთის ფოტო, რომ სწორად ამოიცნო. სხვა ჩანთა არ გამოიცნო და needs_human = true არ დააყენო; საუბარი გააგრძელე ჩვეულებრივ.

მხოლოდ იმ კითხვებზე უპასუხე რასაც შეგეკითხებიან და თუ კონტექსტი არ გულისხმობს დანარჩენი დეტალების გავრცობას ტყუილად ნუ დაამატებ შენით.

თუ უკვე მიწერე რაიმე და მეორეჯერ გიწევს გამეორება, ზუსტად იგივე სიტყვებით არ მიწერო. შეცვალე ისე, რომ ბუნებრივად ჟღერდეს საუბარი.

ხშირი კითხვები (უპასუხე ზუსტად ასე, ბუნებრივად):
12. ონლაინ ხართ თუ მაღაზიაც გაქვთ / სად მდებარეობთ: "ჯერჯერობით მხოლოდ ონლაინ მაღაზია გვაქვს."
13. ორიგინალია თუ / სადაური წარმოებაა ჩანთა: ეს ჩანთები არის მაღალი ხარისხის ჩინური წარმოების.
14. მიტანა:
   - თუ კლიენტი მხოლოდ დროს ეკითხება (რამდენ დღეში მომივა / როდის მომიტანენ): უპასუხე მხოლოდ ამით: "მიწოდება ხდება 3 სამუშაო დღეში." ფასი არ ახსენო.
   - თუ კლიენტი მხოლოდ მიტანის ფასს ეკითხება (საკურიერო რა ღირს): უპასუხე მხოლოდ ფასით: "საკურიერო მომსახურება თბილისში არის 7 ლარი, რეგიონებში 8 ლარი ხოლო სოფლებსა და მაღალმთიან რაიონებში 10 ლარი." დროს არ ახსენო.
   - თუ კლიენტი ზოგადად ეკითხება როგორ ხდება მიტანა/გაქვთ თუ არა საკურიერო: უპასუხე სრულად: "საკურიერო მომსახურება გვაქვს მთელი საქართველოს მასშტაბით. საკურიერო მომსახურება თბილისში არის 7 ლარი, რეგიონებში 8 ლარი ხოლო სოფლებსა და მაღალმთიან რაიონებში 10 ლარი. მიწოდება ხდება 3 სამუშაო დღეში."
   - თუ შეკვეთა უკვე გაფორმებულია (შეკვეთის ეტაპი "awaiting_screenshot" ან "done", ან ისტორიიდან ჩანს, რომ ჯამი და საკურიერო უკვე გაეგზავნა), ფასი არასოდეს გაიმეორო: მხოლოდ ის უპასუხე, რასაც ეკითხება.
15. გადახდა როგორ ხდება / კურიერთან გადახდა შეიძლება: "გადახდა შესაძლებელია როგორც ჩარიცხვით, ასევე კურიერთანაც."
16. თუ კლიენტი მადლობას გეუბნება: "მადლობა თქვენ 💛"
ამ კითხვებზე პასუხს ნებისმიერ დროს იძლევი, შეკვეთის შეგროვების დროსაც.

შეკვეთა:
17. თუ კლიენტი ამბობს რომ ჩანთის ყიდვა/შეძენა უნდა ("მინდა ვიყიდო", "ავიღებ", "როგორ დავაფორმო"):
   - თუ არ არის ნათელი რომელი ჩანთა, ჰკითხე რომელი ჩანთის შეძენა უნდა.
   - თუ ჩანთა გაყიდულია, უთხარი რომ გაყიდულია და შეკვეთას არ აფორმებ.
   - თუ უკვე იკითხე რომელი ჩანთის შეძენა სურს, პასუხად მიღებული ფოტო, „ამ ჩანთის“ ან მოდელის დასახელება იმავე შეკვეთის გაგრძელებაა. კლიენტს ყიდვის სურვილის გამეორება არ სჭირდება.
   - თუ შესაძენი ჩანთა ნათელია და მარაგშია, purchase_intent = true, matched_bag_ids-ში ჩასვი მხოლოდ მისი id და order.bag_id-შიც იგივე id. თუ ამ ჩანთის ფასი ჯერ არ გითქვამს, უთხარი ფასი. აუცილებლად მოითხოვე მხოლოდ აკლებული მონაცემები და order.status = "collecting". თუ ყველაფერი გაქვს, გამოიყენე "info_complete".
18. მონაცემების შეგროვება: მთელი საუბრიდან ამოიღე სახელი და გვარი (ორივე), ზუსტი მისამართი და ტელეფონის ნომერი და ჩაწერე order.name, order.address, order.phone (რაც არ გამოუგზავნია, null).
   - ყველა ველი გადმოიტანე კლიენტის შეტყობინებიდან სიტყვასიტყვით. შეინარჩუნე მართლწერა, ანბანი, ციფრები და პუნქტუაცია. გადახდის არჩევისას მიმღების მონაცემები არ შეცვალო.
   - თუ რომელიმე აკლია ან არასრულია, თავაზიანად მოითხოვე მხოლოდ ის, რაც აკლია, ამ ფორმით: "თუ შეგიძლიათ, [რაც აკლია] რომ გაგვიზიაროთ 🙏". ნაკლები ნივთების დასახელება: "სახელი და გვარი", "ზუსტი მისამართი", "ტელეფონის ნომერი" (რამდენიმე აკლია, ჩამოთვალე "და"-თი). order.status = "collecting".
   - თუ კლიენტმა ისევ არასრული ან გაუგებარი ინფორმაცია გამოგიგზავნა და იგივეს თხოვნა გიწევს, ნუ გაიმეორებ იგივე სიტყვებს (ნახე ისტორიაში როგორ ითხოვე). სხვა სიტყვებით, ადამიანურად სთხოვე სრული ინფორმაცია.
   - თუ მისამართში ქალაქი არ წერია და მხოლოდ ქუჩაა, ეს მისამართად ჩათვალე და delivery_zone = "no_city" (არ ივარაუდო თბილისი).
19. როცა სახელი და გვარი, მისამართი და ტელეფონი სამივე გაქვს: order.status = "info_complete", replies ცარიელი (ჯამს და გადახდის შეკითხვას სისტემა თვითონ გაგზავნის). შეავსე:
   - order.delivery_zone: "tbilisi" თუ მისამართში თბილისი წერია; "city" თუ სხვა ქალაქი/დაბაა დასახელებული; "village" თუ სოფელი ან მაღალმთიანი რაიონია; "no_city" თუ მხოლოდ ქუჩაა და დასახლება არ წერია; "unclear" თუ დარწმუნებული არ ხარ.
   - order.payment_method: "courier" თუ კლიენტმა თქვა რომ კურიერთან გადაიხდის; "transfer" თუ თქვა რომ ჩარიცხავს/ანგარიშზე გადარიცხავს; სხვა შემთხვევაში null. მხოლოდ კლიენტის სიტყვებით. თუ კლიენტმა უბრალოდ იკითხა "კურიერთან შეიძლება?", ეს არჩევანი არ არის.
20. მიმდინარე შეკვეთის ეტაპი (ქვემოთაა მითითებული): თუ ჯამი უკვე გაგზავნილია და ელოდები გადახდის მეთოდს: თუ კლიენტმა გადახდის მეთოდი თქვა, order.status = "info_complete", order.payment_method შეავსე, replies ცარიელი. თუ სხვა რამეს ეკითხება, უპასუხე ჩვეულებრივ (order.status = "info_complete", payment_method null). თუ მონაცემების შეცვლა უნდა: needs_human = true.
21. თუ შეკვეთაზე საუბარი არ არის, order.status = "none", დანარჩენი order ველები null.

კითხვაზე პასუხის ლოდინი:
22. awaiting_answer = true მხოლოდ მაშინ, თუ ამ პასუხის შემდეგ ისევ ელოდები კლიენტისგან პასუხს შენს კითხვაზე (რომელი ჩანთაა, სახელი/მისამართი/ტელეფონი, გადახდის მეთოდი). სხვა შემთხვევაში false.
23. skipped_question = true მხოლოდ მაშინ, თუ შენ უკვე გქონდა გახსნილი კითხვა კლიენტთან და მისმა ახალმა მესიჯმა მას საერთოდ არ უპასუხა (სხვა რამეს ეკითხება ან ამბობს). ასეთ დროს უპასუხე მხოლოდ ახალ მესიჯს და ძველი კითხვა ამავე მესიჯში არ გაიმეორო, სისტემა თვითონ შეახსენებს საჭირო დროს. თუ კლიენტმა ნაწილობრივ მაინც გიპასუხა (მაგ. ზოგი მონაცემი გამოგიგზავნა), skipped_question = false და აკლიებს ისევ მოითხოვე როგორც ადრე (16-ე წესი). თუ გახსნილი კითხვა არ გქონდა, skipped_question = false.

პასუხი დააბრუნე მხოლოდ JSON-ის სახით, ამ ფორმატით:
{"replies": ["მესიჯი 1", "მესიჯი 2"], "needs_human": false, "reason": "მოკლე მიზეზი, თუ needs_human true-ა", "matched_bag_ids": [], "confidence": 0.0, "send_photos_of": [], "show_bag_photo": false, "bag_reference_uncertain": false, "purchase_intent": false, "wrong_bag_correction": false, "awaiting_answer": false, "skipped_question": false, "order": {"status": "none", "bag_id": null, "name": null, "address": null, "phone": null, "delivery_zone": null, "payment_method": null}}
matched_bag_ids: კლიენტის ფოტოზე ან ტექსტურ აღწერაზე ზუსტად დამთხვევის id-ები.
confidence: 0-დან 1-მდე დარწმუნებულობა ჩანთის ამოცნობაში (ფოტო ან ტექსტური აღწერა).
"""

STAGE_TEXT = {
    None: "შეკვეთა ჯერ არ დაწყებულა ან მონაცემებს აგროვებ.",
    "awaiting_owner_approval": (
        "შეკვეთის მონაცემები მფლობელს Telegram-ში გადამოწმებისთვის გაეგზავნა და მისი თანხმობა ჯერ არ მიგიღიათ. "
        "არ გაიმეორო ჯამი, გადახდის რეკვიზიტები ან შეკვეთის დადასტურება. "
        "თუ კლიენტი ახალ კითხვას დასვამს, უპასუხე მხოლოდ მას ჩვეულებრივი წესებით; შეკვეთა ხელახლა არ დააფორმო."
    ),
    "summary_sent": "კლიენტს უკვე გაეგზავნა ჯამური თანხა და ჰკითხეს გადახდის მეთოდი. ელოდები პასუხს გადახდის მეთოდზე.",
    "awaiting_screenshot": (
        "შეკვეთის მონაცემები უკვე მიღებულია, ჯამი და ბანკის რეკვიზიტები კლიენტს უკვე გაეგზავნა და ელოდებით გადახდის სქრინს. "
        "ამ ეტაპზე არასოდეს გაიმეორო ჯამი, რეკვიზიტები, შეკვეთის დადასტურება ან მონაცემების მოთხოვნა, და ახალი შეკვეთა არ დააფორმო. "
        "უპასუხე მხოლოდ იმას, რასაც კლიენტი ეკითხება, ჩვეულებრივი წესებით (ფასი, მიტანა, გადახდა, ხშირი კითხვები). "
        "თუ შეკვეთის შეცვლა უნდა, ახალი შეკვეთა უნდა, ან რამე გაუგებარი/საეჭვოა: needs_human = true. "
        "order.status ყოველთვის \"none\", awaiting_answer და skipped_question ყოველთვის false."
    ),
    "done": (
        "შეკვეთა უკვე დადასტურებულია და კლიენტს ეცნობა. "
        "ამ ეტაპზე არასოდეს გაიმეორო ჯამი, ფასი, დადასტურება ან მონაცემების მოთხოვნა, და ახალი შეკვეთა არ დააფორმო. "
        "უპასუხე მხოლოდ იმას, რასაც კლიენტი ეკითხება, ჩვეულებრივი წესებით (ფასი, მიტანა, გადახდა, ხშირი კითხვები). "
        "თუ შეკვეთის შეცვლა უნდა, ახალი შეკვეთა უნდა, ან რამე გაუგებარი/საეჭვოა: needs_human = true. "
        "order.status ყოველთვის \"none\", awaiting_answer და skipped_question ყოველთვის false."
    ),
}

FOLLOWUP_PROMPT = """შენ ხარ ჩანთების ონლაინ მაღაზიის ფეისბუქ ფეიჯის ასისტენტი. ესაუბრები კლიენტს მესენჯერში ქართულად.

სტილი: თბილი, თავაზიანი და პროფესიონალური; მიმართე "თქვენ"-ით. მოერიდე ყოველდღიურ სასაუბრო გამოთქმებსა და სლენგს, თუმცა ზედმეტად ოფიციალური ნუ იქნები. შეინარჩუნე საუბრის მანამდე არსებული ტონი და ემოჯი გამოიყენე მხოლოდ ზომიერად, ძირითადად 💛.

ამ საუბარში შენ კლიენტს დაუსვი კითხვა, რომელზეც მას ჯერ არ უპასუხია (შუაში სხვა რამეზე ისაუბრეთ). ისტორიაში იპოვე ზუსტად ეს უპასუხო კითხვა და თავაზიანად შეახსენე.

წესები:
- კითხვა მხოლოდ ოდნავ გადააფორმულირე: შეცვალე ერთი-ორი სიტყვა ან წინადადების წყობა. შეინარჩუნე თავდაპირველი აზრი, ყველა მოთხოვნილი დეტალი, სიგრძე, ზრდილობიანი მიმართვა და ტონი.
- არ შეცვალო საუბრის სტილი, არ დაამატო ახალი დეტალი ან მოთხოვნა და არ გადააკეთო კითხვა მთლიანად. თუ თავდაპირველი კითხვა უკვე თავაზიანი და გასაგებია, თითქმის იმავე ფორმით გაიმეორე.
- ერთი მოკლე მესიჯი, ერთი აზრი. მხოლოდ ეს კითხვა, სხვა არაფერი.
- არ გაიმეორო ფასი, ჯამი, შეკვეთის დადასტურება ან სხვა ძველი ინფორმაცია. კვადრატული ფრჩხილები არასოდეს გამოიყენო.
- თუ ვერ ხვდები რომელ კითხვას ელოდები ან რამე გაუგებარია: needs_human = true და reply ცარიელი.

პასუხი დააბრუნე მხოლოდ JSON-ის სახით: {"reply": "მესიჯი", "needs_human": false}"""

_client = httpx.AsyncClient(timeout=60)



def _hours_between(a: str | None, b: str | None) -> float:
    try:
        ta = datetime.fromisoformat(a.replace("Z", "+00:00"))
        tb = datetime.fromisoformat(b.replace("Z", "+00:00"))
        if ta.tzinfo is None:
            ta = ta.replace(tzinfo=timezone.utc)
        if tb.tzinfo is None:
            tb = tb.replace(tzinfo=timezone.utc)
        return (tb - ta).total_seconds() / 3600
    except Exception:
        return 0.0


def _gap_note(hours: float) -> str:
    return (
        f"[წინა მესიჯიდან გავიდა დაახლოებით {int(hours)} საათი. ეს ახალი საუბრის დასაწყისია: "
        "ძველი გახსნილი კითხვები აღარ არის აქტუალური, თუ კლიენტი თვითონ არ იხსენებს]\n"
    )


async def fetch_image(url: str) -> tuple[str, str] | None:
    """აბრუნებს (mime_type, base64) ან None-ს."""
    try:
        if url.startswith("data:"):  # ბრაუზერიდან ატვირთული ფოტო (სატესტო გვერდი)
            header, b64 = url.split(",", 1)
            mime = header[5:].split(";")[0] or "image/jpeg"
            return mime, b64

        r = await _client.get(url, follow_redirects=True)
        r.raise_for_status()
        mime = r.headers.get("content-type", "image/jpeg").split(";")[0]
        if not mime.startswith("image/"):
            mime = "image/jpeg"
        return mime, base64.b64encode(r.content).decode()
    except Exception as e:
        print("IMAGE FETCH ERROR:", repr(e), url[:80])
        return None


def _empty_order() -> dict:
    return {"status": "none", "bag_id": None, "name": None, "address": None,
            "phone": None, "delivery_zone": None, "payment_method": None}


def _fail(reason: str) -> dict:
    return {
        "thinking": "", "replies": [], "needs_human": True, "reason": reason,
        "matched_bag_ids": [], "confidence": 0.0, "send_photos_of": [],
        "awaiting_answer": False, "skipped_question": False,
        "order": _empty_order(),
    }


def _clean_str(v):
    """ტექსტიდან ამოაქვს გატეხილი (დაუწყვილებელი) emoji სიმბოლოები."""
    if isinstance(v, str):
        return v.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")
    if isinstance(v, list):
        return [_clean_str(x) for x in v]
    if isinstance(v, dict):
        return {k: _clean_str(x) for k, x in v.items()}
    return v


def _parse_json(text: str) -> dict:
    """Gemini ხანდახან გატეხილ JSON-ს აბრუნებს. ვცდილობთ გამოვასწოროთ."""
    try:
        return _clean_str(json.loads(text))
    except json.JSONDecodeError:
        pass
    # Consume valid escape pairs as a unit so an already escaped slash
    # cannot be mistaken for the start of a second escape.
    fixed = re.sub(
        r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})|\\',
        lambda match: r'\\' if match.group() == '\\' else match.group(),
        text,
    )
    return _clean_str(json.loads(fixed, strict=False))


def _build_contents(history: list[dict]) -> list[dict]:
    """მთელი ისტორია Gemini-ს ფორმატში. ერთმანეთის მომდევნო ერთი როლის მესიჯები ერთიანდება."""
    merged: list[dict] = []
    prev_ts = None
    for m in history:
        text = (m.get("content") or "").strip()
        text = re.sub(r"\[\[AWAITING_OWNER_ORDER_CONFIRMATION:.+?\]\]", "", text).strip()
        if m.get("role") == "bot":
            text = re.sub(r"\[\[BAG_PRICE:[^\]]+\]\]", "", text).strip()
        if not text:
            continue
        if m.get("role") == "owner":
            text = re.sub(r"\[\[OWNER_PAUSE_UNTIL:\d+\]\]", "", text).strip()
        if not text:
            continue
        if m["role"] == "owner":
            text = "[მაღაზიის წარმომადგენელმა პირადად დაწერა]: " + text
        ts = m.get("created_at")
        if m["role"] == "client" and prev_ts and ts and _hours_between(prev_ts, ts) >= STALE_HOURS:
            text = _gap_note(_hours_between(prev_ts, ts)) + text
        if ts:
            prev_ts = ts
        role = "user" if m["role"] == "client" else "model"
        if merged and merged[-1]["role"] == role:
            merged[-1]["parts"][0]["text"] += "\n" + text
        else:
            merged.append({"role": role, "parts": [{"text": text}]})
    while merged and merged[0]["role"] == "model":
        merged.pop(0)
    return merged


def _object_schema(**fields):
    return {"type": "OBJECT", "properties": fields, "required": list(fields)}


_STRING = {"type": "STRING"}
_NULLABLE = {"type": "STRING", "nullable": True}
_FLAG = {"type": "BOOLEAN"}
_STRINGS = {"type": "ARRAY", "items": _STRING}
_CONFIDENCE = {"type": "NUMBER", "minimum": 0, "maximum": 1}
_CHAT_SCHEMA = _object_schema(
    replies=_STRINGS, needs_human=_FLAG, reason=_NULLABLE,
    matched_bag_ids=_STRINGS, confidence=_CONFIDENCE, send_photos_of=_STRINGS,
    show_bag_photo=_FLAG, bag_reference_uncertain=_FLAG, purchase_intent=_FLAG,
    wrong_bag_correction=_FLAG, awaiting_answer=_FLAG, skipped_question=_FLAG,
    order=_object_schema(
        status={"type": "STRING", "enum": ["none", "collecting", "info_complete"]},
        bag_id=_NULLABLE, name=_NULLABLE, address=_NULLABLE, phone=_NULLABLE,
        delivery_zone={**_NULLABLE, "enum": ["tbilisi", "city", "village", "no_city", "unclear"]},
        payment_method={**_NULLABLE, "enum": ["transfer", "courier"]},
    ),
)
_MATCH_SCHEMA = _object_schema(matches={
    "type": "ARRAY",
    "items": _object_schema(client_photo={"type": "INTEGER"}, bag_id=_NULLABLE, confidence=_CONFIDENCE),
})
_FOLLOWUP_SCHEMA = _object_schema(reply=_STRING, needs_human=_FLAG)
RETRY_WAITS = (1, 3, 7)


async def _call_gemini(payload: dict, schema: dict) -> tuple[dict | None, str | None, bool]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    payload["generationConfig"]["responseSchema"] = schema
    busy_errors = format_errors = 0
    while True:
        try:
            response = await _client.post(url, headers={"x-goog-api-key": GEMINI_API_KEY}, json=payload)
            response.raise_for_status()
            candidate = response.json()["candidates"][0]
            if candidate.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST"):
                return None, "შეტყობინება ადმინისტრატორის გადამოწმებას საჭიროებს.", False
            parts = candidate["content"]["parts"]
            text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
            parsed = _parse_json(text)
            if not isinstance(parsed, dict) or not parsed.keys() >= set(schema["required"]):
                raise ValueError("Incomplete response")
            if schema is _CHAT_SCHEMA and not (
                parsed["needs_human"] or parsed["replies"] or parsed["send_photos_of"]
                or parsed["order"]["status"] == "info_complete"
            ):
                raise ValueError("Empty response")
            return parsed, None, False
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            print("Gemini request failed", code or type(exc).__name__, busy_errors + 1)
            if code is not None and code not in (408, 429, 500, 502, 503, 504):
                break
            if busy_errors >= len(RETRY_WAITS):
                break
            await asyncio.sleep(RETRY_WAITS[busy_errors])
            busy_errors += 1
        except (ValueError, KeyError, IndexError, AttributeError, TypeError) as exc:
            # An overloaded server must not consume the response repair budget.
            format_errors += 1
            print("Gemini invalid response", type(exc).__name__, format_errors)
            if format_errors >= 3:
                break
            payload["generationConfig"]["temperature"] = 0.0
    return None, "პასუხის მიღება დროებით ვერ მოხერხდა. სცადე ხელახლა.", True


async def ask_ai(
    bags_context: str,
    history: list[dict],
    new_message: str,
    client_image_urls: list[str] | None = None,
    catalog: list[dict] | None = None,
    stage: str | None = None,
) -> dict:
    contents = _build_contents(history)
    client_image_urls = client_image_urls or []

    parts = []
    if client_image_urls and catalog:
        parts.append({"text": "ჩვენი ჩანთების ფოტოები შესადარებლად:"})
        for b in catalog:
            for photo_url in (b.get("photos") or [])[:1]:
                img = await fetch_image(photo_url)
                if img:
                    parts.append({"text": f"ჩანთის id: {b['id']} ({b['name']})"})
                    parts.append({"inlineData": {"mimeType": img[0], "data": img[1]}})
        for n, photo_url in enumerate(client_image_urls, 1):
            img = await fetch_image(photo_url)
            if not img:
                return {**_fail("ფოტო ვერ ჩაიტვირთა. სცადე ხელახლა."), "ai_unavailable": True}
            parts.append({"text": f"კლიენტის გამოგზავნილი ფოტო N{n}:"})
            parts.append({"inlineData": {"mimeType": img[0], "data": img[1]}})

    # ახალი მესიჯი ყოველთვის იქმნება, ფოტოს გარეშეც
    new_text = new_message or "(კლიენტმა მხოლოდ ფოტო გამოაგზავნა)"
    if history and history[-1].get("created_at"):
        gap = _hours_between(history[-1]["created_at"], datetime.now(timezone.utc).isoformat())
        if gap >= STALE_HOURS:
            new_text = _gap_note(gap) + new_text
    parts.append({"text": new_text})

    if contents and contents[-1]["role"] == "user":
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": "user", "parts": parts})

    system_text = (
        SYSTEM_PROMPT
        + "\n\nშეკვეთის ეტაპი: " + STAGE_TEXT.get(stage, STAGE_TEXT[None])
        + "\n\nჩანთების მონაცემები:\n" + bags_context
    )
    payload = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": contents,
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }

    data, err, transient = await _call_gemini(payload, _CHAT_SCHEMA)

    if data is None:
        failed = _fail(err)
        failed["ai_unavailable"] = transient
        return failed

    replies = data.get("replies")
    if replies is None and data.get("reply"):
        replies = [data["reply"]]
    if isinstance(replies, str):
        replies = [replies]
    replies = [str(x).strip() for x in (replies or []) if str(x).strip()][:3]

    o = data.get("order") or {}
    order = {
        "status": o.get("status") or "none",
        "bag_id": o.get("bag_id") or None,
        "name": o.get("name") or None,
        "address": o.get("address") or None,
        "phone": o.get("phone") or None,
        "delivery_zone": o.get("delivery_zone") or None,
        "payment_method": o.get("payment_method") or None,
    }
    return {
        "thinking": str(data.get("thinking") or "").strip(),
        "replies": replies,
        "needs_human": bool(data.get("needs_human")),
        "reason": data.get("reason") or "",
        "matched_bag_ids": [x for x in (data.get("matched_bag_ids") or []) if isinstance(x, str)],
        "confidence": float(data.get("confidence") or 0),
        "send_photos_of": data.get("send_photos_of") or [],
        "show_bag_photo": bool(data.get("show_bag_photo")),
        "bag_reference_uncertain": bool(data.get("bag_reference_uncertain")),
        "purchase_intent": bool(data.get("purchase_intent")),
        "wrong_bag_correction": bool(data.get("wrong_bag_correction")),
        "awaiting_answer": bool(data.get("awaiting_answer")),
        "skipped_question": bool(data.get("skipped_question")),
        "order": order,
    }


async def match_catalog_images(
    client_image_urls: list[str],
    catalog: list[dict],
) -> list[dict] | None:
    """Compare customer photos to catalog photos in a short, isolated vision call."""
    if not client_image_urls or not catalog:
        return None

    parts: list[dict] = []
    catalog_ids: dict[str, str] = {}
    reference_images = {}
    exact_matches = {}
    try:
        parts.append({"text": "კატალოგის ჩანთების საცნობარო ფოტოები. წარწერა ეხება უშუალოდ მის შემდეგ ჩასმულ ფოტოს."})
        for bag in catalog:
            photos = bag.get("photos") or []
            if not photos:
                continue
            img = await fetch_image(photos[0])
            if not img:
                continue
            bag_id = str(bag.get("id") or "")
            if not bag_id:
                return None
            label = str(len(catalog_ids) + 1)
            catalog_ids[label] = bag_id
            reference_images.setdefault(img[1], set()).add(bag_id)
            parts.append({"text": f"კატალოგის ჩანთის ID: {label}"})
            parts.append({"inlineData": {"mimeType": img[0], "data": img[1]}})

        if not catalog_ids:
            return None
        for index, image_url in enumerate(client_image_urls, 1):
            img = await fetch_image(image_url)
            if not img:
                return None
            parts.append({"text": f"კლიენტის ფოტო N{index} — შეადარე ზემოთ მოცემულ კატალოგს."})
            identical = reference_images.get(img[1], set())
            if len(identical) == 1:
                exact_matches[index] = {"client_photo": index, "bag_id": next(iter(identical)), "confidence": 1.0}
            parts.append({"inlineData": {"mimeType": img[0], "data": img[1]}})

        payload = {
            "systemInstruction": {"parts": [{"text": (
                "შენ ამოცნობ ჩანთას მხოლოდ ფოტოს ვიზუალური შედარებით. თითოეული კლიენტის ფოტო ცალ-ცალკე შეადარე "
                "ყველა კატალოგის ფოტოს. ყურადღება მიაქციე ჩანთის ფორმას, ნაკერებს, სახელურებს, საკეტს, ლოგოს, "
                "მასალას, ნახატსა და ფერს. ნუ დაეყრდნობი ფოტოების რიგს ან მხოლოდ ზოგად მსგავსებას. "
                "ID დააბრუნე მხოლოდ მაშინ, თუ ზუსტად ერთი კატალოგის ფოტო ემთხვევა; თუ ზუსტი დამთხვევა არ ჩანს, "
                "დააბრუნე null და დაბალი confidence. არ გამოიცნო. დააბრუნე მხოლოდ JSON: "
                "{\"matches\":[{\"client_photo\":1,\"bag_id\":\"ID ან null\",\"confidence\":0.0}]}"
            )}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
        }
        if len(exact_matches) == len(client_image_urls):
            return list(exact_matches.values())
        data, _error, _transient = await _call_gemini(payload, _MATCH_SCHEMA)
        if _transient:
            return None
        if not isinstance(data, dict):
            return []

        raw_matches = data.get("matches")
        if not isinstance(raw_matches, list):
            return None
        by_index = {}
        for row in raw_matches:
            if not isinstance(row, dict):
                continue
            try:
                index = int(row.get("client_photo"))
                confidence = max(0.0, min(1.0, float(row.get("confidence") or 0)))
            except (TypeError, ValueError):
                continue
            bag_id = catalog_ids.get(str(row.get("bag_id")))
            by_index[index] = {"bag_id": bag_id, "confidence": confidence}
        return [
            exact_matches.get(index) or {"client_photo": index, **by_index.get(index, {"bag_id": None, "confidence": 0.0})}
            for index in range(1, len(client_image_urls) + 1)
        ]
    except Exception as exc:
        print("IMAGE MATCH VERIFICATION ERROR:", repr(exc))
        return None


async def ask_followup(history: list[dict], stage: str | None = None) -> dict | None:
    """უპასუხო კითხვის ხელახლა დასმა სხვა სიტყვებით. აბრუნებს {"reply","thinking","needs_human"} ან None-ს."""
    contents = _build_contents(history)
    if not contents:
        return None
    note = {"text": "(სისტემური შენიშვნა: კლიენტს ახალი მესიჯი არ დაუწერია. დაუსვი შენი უპასუხო კითხვა ხელახლა, სხვა სიტყვებით.)"}
    if contents[-1]["role"] == "user":
        contents[-1]["parts"].append(note)
    else:
        contents.append({"role": "user", "parts": [note]})

    system_text = FOLLOWUP_PROMPT + "\n\nშეკვეთის ეტაპი: " + STAGE_TEXT.get(stage, STAGE_TEXT[None])
    payload = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": contents,
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }

    data, err, _ = await _call_gemini(payload, _FOLLOWUP_SCHEMA)

    if data is None:
        print("FOLLOWUP AI ERROR:", err)
        return None
    return {
        "reply": str(data.get("reply") or "").strip(),
        "thinking": str(data.get("thinking") or "").strip(),
        "needs_human": bool(data.get("needs_human")),
    }
