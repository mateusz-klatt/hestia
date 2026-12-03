# Informacje o wydaniu v2.0.0

> **Status** · Projekt do UAT właściciela na podstawie `49f61658`. Zakres zmian od
> `v1.8.0` obejmuje migracje SQLite `0020`–`0039` oraz kontrakt OpenAPI
> `0.24.0` → `0.81.0`.

## Podsumowanie

Budżet zyskuje pulpit miesięczny, prognozę zobowiązań i widok kwarantanny.
Paragony można przeglądać, poprawiać i powiązać z wyciągiem, a opcjonalny import
Gmail rozpoznaje więcej dokumentów i potwierdzeń. Regułę z wydatków bez kategorii
tworzy się w widoku **Kategorie i reguły**. Zaokrąglona płatność kartą może pasować do
paragonu z sąsiedniego dnia, a odczyt pozycji zachowuje rabat i kaucję. Zbiorcze
zatwierdzanie paragonów zapisuje powiązanie z bankiem. Ręczne przekazanie jest
odczytywane i zostaje do przeglądu. Wydanie usprawnia też synchronizację
kalendarzy i rozszerza uprawnienia dla klientów przeglądarkowych i urządzeń.

## Zmiany według obszaru

### Budżet

- **Miesiąc** domyślnie ukrywa przelewy własne, spłaty kart i pozycje wykluczone. Filtr **Wszystkie** je przywraca. #336
- Zwykłe zaksięgowane zakupy wchodzą do budżetu bez ręcznego zatwierdzania rodzaju wydatku. #313
- Zakupy na rozpoznanych kartach kredytowych przestały trafiać do listy możliwych spłat. #231
- Rozpoznawanie spłat kart uwzględnia wybrane rachunki i jednoznaczne dane banku, ograniczając podwójne liczenie wydatków. Prognoza rozdziela opłaty cykliczne według rachunku i rytmu płatności. #319
- Zwroty dziedziczą kategorię z pasującej reguły wydatku u sprzedawcy. #285
- Pulpit **Budżet miesiąca** pokazuje wpływy, wydatki, dostępną pulę, tempo wydatków i limity kategorii. #230
- Konfigurowalne okno dochodów pozwala przypisać wpływy z końca miesiąca do budżetu następnego miesiąca. #233
- Oczekiwane daty wpływów mieszczą się w wybranym oknie, a zaksięgowany dochód w tym oknie jest widoczny jako aktywność. #234
- Pulpit miesiąca pokazuje wykres tempa wydatków, porównanie miesięcy i podział na kategorie. #236
- Na wykresie tempa wydatków prognoza rośnie skokowo w terminach płatności i wyróżnia zaległe zobowiązania. #250
- Spending pace uses reporting dates. The chart and summary account for upcoming commitments and paid instalments and insurance covered by rent. Estimated upcoming amounts are marked in the chart. #376
- On wide screens, opening a Month Budget chart's data table expands its card across both columns. #379
- The Month Budget cumulative spending chart fills its card and preserves its proportions. #380
- Pulpit pokazuje zadłużenie kart kredytowych i pozwala ustawić limit dla każdej karty. #286
- Odsyłacz przy wyniku tymczasowym otwiera listę transakcji ograniczoną do pozycji wymagających sprawdzenia. #247
- **Kwarantanna** pokazuje, które zapisy bankowe pominięto w podsumowaniu i z jakiego powodu. #222
- Kwarantanna pomija nieistotne duplikaty importu. Właściciel może odrzucić nierozstrzygniętą pozycję lub całą partię po potwierdzeniu. #335
- Wybór transakcji otwiera panel ze szczegółami i dokumentami. Kategorię można zmienić w tym panelu. #308
- Nagłówki tabeli sortują transakcje według daty, kategorii lub kwoty. #310
- Widok miesiąca pobiera kolejne strony transakcji w tle, a widok roku porządkuje sumy na kartach. #244
- Zestawienia mieszczą się na wąskich ekranach, a lista zachowuje kolejność podczas parowania przelewów. #253
- Kwoty na kartach podsumowania mieszczą się w jednym wierszu. #235
- Transakcje z miesiąca lub roku można wyeksportować do XLSX lub CSV. #256
- Drzewo kategorii pokazuje sumy i limity dla całych gałęzi. #248
- Jednorazowy wydatek może mieć własną etykietę widoczną na wykresach i w zestawieniach. #251
- Kolory kategorii są spójne między widokami budżetu. #257
- Wykres pokazuje osiem największych kategorii głównych, łączy resztę w **Pozostałe** i wyróżnia gotówkę stałym kolorem. #258
- Kategorie główne mają zapisywane kolory, które można ponownie rozłożyć równomiernie. #268
- Krótszy pasek nawigacji grupuje rzadziej używane widoki. Kliknięcie kategorii otwiera jej edytor. #316
- Przewijane tabele wykresów, wyraźniejsze drzewo kategorii i pojedyncza aktywna karta ułatwiają pracę na telefonie. #320
- Podgląd i zapis reguł w partiach przyspieszają klasyfikowanie transakcji. #242
- Właściciel może zapisać do 5000 reguł budżetu. #246
- Reguła może dopasować transakcję po rachunku kontrahenta, z numerem maskowanym w interfejsie. #259
- Regułę rachunku kontrahenta można rozpocząć z listy transakcji. #266
- W widoku **Kategorie i reguły** zwinięta sekcja **Bez kategorii** zbiera obciążenia z zakresu **Ostatnie 12 miesięcy**. Pokazuje **Liczba transakcji** i jedną kwotę w walucie grupy, a pojedyncze grupy sprzedawców zwija pod **Pozostałe ({count})**. Pomija wpływy, przelewy własne, spłaty kart rozpoznane jako przelew oraz pozycje wykluczone. #351 #357
- **Utwórz regułę** otwiera edytor. Edytor uzupełnia warunek na podstawie grupy i wybiera sugerowaną kategorię, jeśli jest dostępna. Najpierw liczy się **Historia transakcji**, potem **Powiązany paragon**, a na końcu **Podobna reguła**. **Podgląd** podaje, ile pozycji obejmie reguła. Zapis następuje po **Zapisz regułę**, a zmiana szkicu usuwa podgląd. #351
- **Miesiąc** i **Rok** pokazują **5 największych kategorii**. W **Miesiącu** odnośnik **Wszystkie kategorie i limity →** otwiera **Budżet miesiąca** wybranego miesiąca. W **Roku** **Pokaż wszystkie kategorie** rozwija tabelę w tym samym widoku. #357
- Gdy miesiąc ma wydatki bez kategorii, widać ich liczbę i **Uporządkuj**. Zero takich wydatków ukrywa odnośnik. Niepełna lista oraz widok **Rok** pokazują **Uporządkuj transakcje bez kategorii**. Odnośnik otwiera rozwiniętą sekcję **Bez kategorii**. #357
- Opis bez kontrahenta, złożony z ogólnych słów bankowych, trafia do grupy **Pozostałe** w swojej walucie, z napisem **Brak sugerowanej kategorii** i bez **Utwórz regułę**. Grupy sprzedawców zachowują dotychczasowy podgląd i zapis. #357
- Kolejne otwarcia miesiąca, roku, prognozy, limitów i zestawień korzystają z przygotowanego zestawienia właściciela. Kwoty, kategorie i wykluczenia pozostają takie same, a zapis odświeża zestawienie. #355
- Kategorie i etykiety mogą mieć tłumaczenia wyświetlane według preferencji użytkownika. #265
- Interfejs budżetu korzysta z 45 katalogów językowych. #270

### Paragony

- **Paragony i dowody** domyślnie pokazują status **Wymaga działania**, który obejmuje kilka statusów. Ostatni wybór filtra jest zapamiętywany. #337
- Filtry stosują się od razu. Edycja zachowuje pozycję listy, a panel szczegółów pozwala przechodzić między dokumentami i automatycznie przejść dalej po zatwierdzeniu. #322
- Nowy widok pozwala znaleźć i poprawić paragony, faktury oraz potwierdzenia płatności. #287
- Wklejony tekst paragonu można rozpoznać, zatwierdzić i powiązać z transakcją. #238
- Szczegóły pokazują propozycje dopasowania również dla szkiców i importów. Okno wyszukiwania dla faktury uwzględnia termin płatności. #292
- Dopasowania są sortowane według siły przed ograniczeniem listy. Słabe dopasowanie po opisie nie wystarcza do powiązania zbiorczego. #293
- Jeden silny kandydat bankowy jest wstępnie wybrany w szczegółach paragonu. #294
- Dokładny identyfikator płatności ma pierwszeństwo w dopasowaniu. Opcjonalne powiązanie zbiorcze obejmuje jednoznaczne dopasowania po identyfikatorze. #300
- Dwa lub więcej paragonów można powiązać z jedną transakcją bankową po uzgodnieniu ich sumy. #317
- Powiązany dokument lub transakcję widać w **Miesiącu** i **Paragonach i dowodach**. #323
- Open the linked document's details directly from an expense in **Miesiąc** when current receipt access allows it. #383
- Gdy metoda płatności jest nieznana, potwierdzenie płatności może otrzymać propozycje z wszystkich aktywnych rachunków właściciela. #340
- Właściciel może ręcznie wyszukać zaksięgowane obciążenie według daty, rachunku, opisu lub zakresu kwot i wybrać je w szczegółach paragonu. #341
- Numer faktury lub silna referencja pomaga odnaleźć późną spłatę. Jednoznaczne zaokrąglenie płatności kartą jest widoczne osobno od sumy dokumentu. #339
- Zaokrąglona w górę płatność kartą może pasować, gdy jej data transakcji wypada dzień przed zakupem, w dniu zakupu albo dzień po nim. Gdy brakuje daty transakcji, liczy się data księgowania od dnia zakupu do trzech dni później. Kandydata blokuje sąsiedni paragon spełniający tę samą regułę oraz inny paragon z dokładną kwotą albo identyfikatorem faktury. Dokładna kwota ma pierwszeństwo. Zapis powiązania zawsze wymaga potwierdzenia właściciela. Przy niezerowym odstępie dat wybór w **Zatwierdź i powiąż** musi być jawny. Interfejs wstępnie zaznacza tylko jedyne silne zaokrąglenie z tego samego dnia. #348
- Dopasowanie walutowe wykorzystuje kwotę pierwotną banku lub inne jednoznaczne dane o przewalutowaniu. Przy ich braku kurs NBP może dać sugestię do ręcznego zatwierdzenia. #342
- Wyszukiwanie transakcji dla dokumentu w obcej walucie może uwzględnić zaksięgowane obciążenia w PLN. Wyszukiwanie i ręczne powiązanie obciążenia w PLN w tym oknie wymagają dostępnego kursu NBP z pamięci podręcznej. #367
- Powiązany dokument można dołączyć jako dowód płatności, gdy jest jeden kwalifikujący się, potwierdzony paragon z transakcją. #344
- Dokument sprzedawcy oraz potwierdzenie od operatora płatności mogą uzupełnić się jako dowody, gdy jedno z nich ma już powiązanie bankowe i spełnione są warunki dopasowania. Pasujące obciążenie dostępne do powiązania jest nadal pokazywane w szczegółach. #365 #369 #374
- A merchant receipt can be attached to a linked gateway payment confirmation when the receipt total plus the documented gateway fee equals the booked debit. The bank link stays with the gateway confirmation. #381
- A compatible Vesta build can read receipt groups and separate gateway evidence within the device's assigned budget. The owner can see a masked payment summary when the payment still matches and the token has the required access. #385
- Niepełny odczyt pozycji można zatwierdzić według sumy dokumentu, z pozycją wyrównującą lub samą sumą. #321
- OCR dokładniej odczytuje ilości, rabaty i podział płatności. #309
- OCR zachowuje zweryfikowane pozycje bez nazw i odzyskuje rozdzielone rabaty. #314
- OCR potrafi odtworzyć pozycje rozdzielone na kolumny i usuwa zbędne oznaczenia jednostek z nazw. #326
- OCR odzyskuje nazwy i kwoty pozycji także wtedy, gdy suma częściowa już się zgadza, i zachowuje kolejność identycznych produktów. Rabat OPUST dopisuje do poprzedniej pozycji jako **Rabat**, a kaucja zostaje osobną pozycją. Z nazw znikają końcówki sztuk i fragmenty obliczeń. Pozostają wymiary takie jak `Kabel 2x1,5` oraz nazwa taka jak `PALIWO 95`. #350
- Rozpoznany NIP sprzedawcy pozwala wyświetlić jego ujednoliconą nazwę, a edytor zachowuje oryginalny odczyt. #331
- NIP nabywcy w odczycie OCR nie jest używany jako identyfikator sprzedawcy. #333
- Etykiety w edytorze pozycji są nad odpowiadającymi im polami. #325
- Urządzenie Vesta z uprawnieniem do dopasowywania może wyszukać obciążenie i ręcznie powiązać je z paragonem przez kontrakt `0.71.0`. #352
- Szczegóły paragonu na dużej księdze korzystają z indeksów dat z migracji `0038` i otwierają się szybciej, także przy jednym włączonym rachunku. Zestaw kandydatów pozostaje ten sam. #354 #360
- Faktura może zaproponować dokładne obciążenie rachunku bieżącego, także polecenie zapłaty, w oknie od dnia przed datą wystawienia do 14 dni po późniejszej z daty wystawienia i terminu płatności. Wybór w **Zatwierdź i powiąż** jest jawny. Druga oczekująca faktura, która może zgłosić to samo obciążenie, zostawia dokument bez jednoznacznej propozycji. #356
- Oznaczenie płatności kartą występujące po separatorze w opisie, na przykład po nazwie sprzedawcy, wystarcza do rozpoznania zaokrąglenia. Okna dat pozostają jak w #348. Dokładna kwota i konkurencyjny paragon mają pierwszeństwo. #356
- Jedno wolne obciążenie w PLN, mieszczące się jednocześnie w 2% i 5 PLN oraz zgodne z wyróżniającą nazwą sprzedawcy, pojawia się jako **Podobna kwota** z podpisaną różnicą. **Zatwierdź dokument** czeka na jawny wybór w **Zatwierdź i powiąż**. Silniejsze dopasowanie ma pierwszeństwo. #356
- **Zatwierdź pewne dopasowania** pokazuje tylko wiersze z jednym silnym, wolnym kandydatem. Są wstępnie zaznaczone, a **Zatwierdź zaznaczone** zapisuje powiązania z bankiem. Aby uwzględnić pozostałe wiersze w podglądzie, najpierw zaznacz je na liście i kliknij **Zatwierdź zaznaczone ({count})**. Wiersz **Zatwierdź bez powiązania** startuje odznaczony. Słaby kandydat, kilku kandydatów, rezerwacja albo dopasowanie walutowe mają **Otwórz szczegóły** i pozostają poza zapisem zbiorczym. **Zaznacz paragony od {merchant}** zmienia tylko zaznaczenie na liście. #361
- **Wybierz transakcję…** ma **Sortowanie** ustawione na **Najbliższa data**, a potem kwotę. **Najbliższa kwota** sortuje najpierw po różnicy kwoty, a potem po odległości daty. Przy wyniku widać różnicę dni jako `{days} d`. **Pokaż powiązane** dodaje zajęte obciążenia z **Powiązany paragon: {details}**, **Zarezerwowana dla grupy paragonów** albo **Część przelewu**. Zajęty wiersz pozostaje nieaktywny jako powiązanie. Kwalifikujący się wiersz ma **Dołącz jako dowód do paragonu**. #363
- Urządzenie Vesta z uprawnieniami właściciela `budget.receipts.match` i `budget.receipts.edit` może odczytać sugestię dowodu płatności i dołączyć dokument do paragonu tego właściciela przez kontrakt `0.74.0`. Dołączenie wchodzi we wspólny limit 30 żądań na minutę. #359

### Gmail

- Gdy import jest włączony, domyślna polityka rozszerza wyszukiwanie poza listę nadawców. Tryb ścisły wymaga skonfigurowanych reguł i uwierzytelnienia nadawcy, a kolejka w tym trybie wstrzymuje import przy 200 oczekujących dokumentach. #312
- Wadliwy PDF jest izolowany, gdy parser działa po sprawdzeniu. Powtarzający się błąd tego samego dokumentu trafia do błędów importu, by synchronizacja mogła ruszyć dalej. #338
- Jeśli kilka dokumentów pasuje do jednego obciążenia karty, przypadek trafia do przeglądu. Wcześniejsze automatyczne powiązanie może zostać cofnięte. #318
- Opcjonalny import faktur działa w osobnym zakresie dostępu Gmail tylko do odczytu. #260
- Synchronizacja trafia do kolejki w tle, a obsługiwane ręczne przekazania mogą trafić do przeglądu. #267
- Izolowany parser odczytuje tekst z załączonych PDF-ów w określonych limitach. #278
- Import podaje przyczyny niepowodzenia odczytu, rozpoznaje PDF-y wysłane jako pliki binarne i obsługuje ponowienie po poprawie parsera. #279
- Obsługiwanych jest więcej układów faktur telekomunikacyjnych. #280
- Wiadomość potwierdzająca płatność może utworzyć dokument również bez załącznika PDF. #284
- Wiadomość od operatora płatności jest dowodem zapłaty, z informacją o stanie płatności i opłacie, gdy są dostępne. #295
- Ręczne przekazanie może zachować dane płatności z oryginalnej wiadomości. #296
- Odczyt przekazań rozpoznaje dodatkowe sposoby wyróżniania kwot i zapisu wiadomości w HTML. #297
- Odczyt przekazań lepiej rozróżnia referencję operatora od identyfikatora transakcji i zachowuje datę oryginalnej wiadomości. #301
- Zaufani nadawcy dokumentów mogą być źródłem PDF-ów spoza gotowych szablonów faktur. #303
- Pozycje z obsługiwanych potwierdzeń zakupów i subskrypcji są importowane po uzgodnieniu z sumą. #305
- Opisy zachowują polskie znaki, a powiadomienia o anulowaniu zamówienia są pomijane. #307
- Dopasowanie kartowe rozpoznaje także faktury krajowej jednostki obsługiwanego dostawcy. #327
- Ręczne przekazanie jest odczytywane tymi samymi parserami dokumentów i potwierdzeń, w tym z PDF-u, i dostaje status **Do przeglądu**. Ponowne odczytanie pustego przekazania zachowuje identyfikator oraz istniejące powiązanie i pomija dokument już poprawiony lub zatwierdzony. #362
- PDF w przekazaniu jest odczytywany także bez nazwy pliku i z zagnieżdżonej wiadomości. Gdy obok skrótu płatności jest czytelna faktura, zapisana zostaje faktura. Ponowienie obejmuje też nieudane, nieedytowane przekazy. Status importu Gmail pokazuje zbiorcze liczniki według przyczyny niepowodzenia odczytu. #366
- Długie pliki PDF można odczytać z zachowaniem początku i końca. Faktura z przekazania może trafić do przeglądu z podstawowymi danymi. Gdy załącznika nie można odczytać, szczegóły mogą wskazać hasło, przekroczenie rozmiaru, błędny format lub przekroczony czas odczytu. #371
- Ręcznie przekazane faktury i potwierdzenia wykorzystują także dane z treści i nagłówków przekazania. W **Paragonach i dowodach** właściciel może użyć **Ponów parsowanie**. Widok pokazuje stan zadania i odświeża listę po zakończeniu. #377
- Gmail retry status distinguishes a running batch from one waiting to resume. The receipt list refreshes when the resumed batch completes. #378

### Prognoza

- Konflikt szacunku kategorii pomija ją i wyświetla informację o konflikcie. Pozostałe zobowiązania są nadal dostępne. #252
- Harmonogram kredytu i powiązana rata o zmiennym oprocentowaniu pojawiają się jako jedno zobowiązanie. Właściciel może powiązać referencję z historią płatności. #334
- **Prognoza** pokazuje przyszłe raty i wykryte cykliczne opłaty według miesiąca i waluty. #228
- Szacunki nieregularnych rachunków mogą korzystać z historii wydatków skonfigurowanej kategorii. #249
- Opłata miesięczna może pozostać w tej samej serii po zmianie ceny. #311
- A confirmed document can supply a merchant name. The bank history keeps recurring payments together when a document is available for a single month. #376
- Jednoznaczna referencja polisy pomaga utrzymać jedną serię po zmianie składki. #330
- Gdy harmonogram obejmuje ratę i składkę, kwalifikująca się para obciążeń może zostać uwzględniona jako jedno zobowiązanie. Szczegóły prognozy pokazują, które obciążenia obejmuje harmonogram. #368
- Szacowane kwoty są wyświetlane z dokładnością do jednostki rozliczeniowej waluty. #289
- Wykres i tabela stosują to samo zaokrąglenie, także gdy suma łączy kwoty zaplanowane i szacowane. #290

### Kalendarz

- Przy niezmienionym kalendarzu odpytywanie CalDAV sprawdza metadane i może pominąć pobieranie treści zdarzeń. #324
- Adres użytkownika CalDAV jest ustalany od katalogu głównego usługi, a diagnostykę synchronizacji można włączyć przy rozwiązywaniu problemów. #329
- Pełne pobranie CalDAV ponownie wykorzystuje rozpoznane, zweryfikowane zdarzenia i ich wyjątki. #349
- Agenda w Vesta może pobrać wystąpienia cyklicznych zdarzeń w wybranym przedziale dat. #282
- The weekly browser view shows recurring occurrences on their scheduled days, including moved exceptions. #384
- Opcjonalne monitorowanie terminów zgłasza nowe i lepsze terminy w prywatnej **Skrzynce** właściciela. #304

### Czujniki

- Skonfigurowany drugi czujnik 433 MHz może dostarczać temperaturę łóżeczka zamiast odczytu z Tuya. #275
- Wilgotność przy łóżeczku jest wyświetlana informacyjnie. Przy włączonym ostrzeganiu dostępny jest też stan baterii czujnika. #332

### Bezpieczeństwo

- Pierwsza własna zmiana uprawnień po przejściu na katalog przełącza instalację w tryb niestandardowy. Dotychczasowa operacja zmiany roli zwraca wtedy `409 legacy_role_changes_disabled`. #291
- Gdy budżet wymaga nowszej sesji przeglądarkowej, komunikat wskazuje ponowne logowanie. #298
- Logowanie nowego urządzenia hasłem osiąga limit przy pięciu aktywnych tokenach. Odnowienie tokenu pod tą samą nazwą pozostaje dostępne. #271
- Właściciel może aktywować nowy format sesji oraz uprawnienia do własnego budżetu. #281
- Katalog uprawnień umożliwia klientom sprawdzanie dostępnych funkcji i dostępu zalogowanego użytkownika. #288
- Logowanie przez QR, wymiana sesji na token urządzenia i delegowany dostęp do paragonów korzystają z jawnie przyznanych uprawnień. #291
- Odczyt udostępnionego budżetu domowego wymaga przyznanego dostępu. #239
- Nadany dostęp domowy obejmuje uprawnionych obserwatorów i operatorów. #263
- Parowanie jednorazowym kodem wydaje token ograniczony do operacji na paragonach i pozwala właścicielowi odwołać urządzenie. #262
- Logowanie urządzenia hasłem i anulowanie kodu są dostępne obok parowania. #269
- Parowanie kodem generuje wpis o nowym urządzeniu w prywatnej **Skrzynce** właściciela. #277
- Zweryfikowane numery IBAN są maskowane w paragonach także wtedy, gdy kolejny wiersz zawiera inne dane. #315
- Maskowanie IBAN korzysta ze wspólnych reguł podczas odczytu i zapisu. #328
- Znaki sterujące z tekstu dostawcy są neutralizowane lub odrzucane, by zachować spójny odczyt danych. #232
- Polityka prywatności i warunki opisują budżet, prognozę, paragony i opcjonalny import Gmail. #237
- Ręcznie przekazana wiadomość pozostaje dokumentem do przeglądu. Treść przekazania nie jest traktowana jako uwierzytelniona poczta nadawcy i nie otrzymuje skutków zaufanego dowodu, powiązania ani anulowania. #362

### API contract

#### Zgodność klientów

- **Zmiana odpowiedzi w `0.33.0`** · Konflikt szacunku kategorii zwraca HTTP `200` i opcjonalne `summary.baseline_conflicts`. Klienci `0.31.0`–`0.32.0` obsługujący `budget_forecast_config_conflict` powinni czytać nowe pole. #252
- **Zmiana synchronizacji Gmail w `0.42.0`** · Żądanie ręcznej synchronizacji jest kolejkowane i zwraca HTTP `202`. Postęp odczytuje się ze statusu importu. #267
- **Zmiana limitu w `0.71.0`** · Szczegóły paragonu i wyszukiwanie transakcji współdzielą limit 30 żądań na minutę na token urządzenia. Ręczne powiązanie wymaga uprawnienia `budget.receipts.match`. #352
- **Nowy podgląd w `0.73.0`** · `POST /api/budget/receipts/bulk-preview` wymaga tego kontraktu. Starszy kontrakt zwraca 404. #361
- **Zmiana limitu w `0.74.0`** · Dołączenie dowodu z tokenu urządzenia korzysta z limitu 30 żądań na minutę wspólnego ze szczegółami i wyszukiwaniem. Wymaga uprawnień właściciela `budget.receipts.match` i `budget.receipts.edit`. #359
- **Zmiana kolejności w `0.76.0`** · Wyszukiwanie transakcji paragonu domyślnie sortuje po odległości daty. Klient z kontraktem poniżej `0.76.0` dostaje dotychczasową kolejność po różnicy kwoty. #363

#### Od `0.24.0` do `0.81.0`

Wersje poniżej odpowiadają kontraktowi po scaleniu lub progowi negocjacji danej
funkcji. Pełny wykaz operacji i schematów jest w [OpenAPI](api/openapi.json).

- `0.25.0` · Odczyt kwarantanny przez `GET /api/budget/analytics/quarantine`. #221
- `0.26.0` · Odczyt prognozy przez `GET /api/budget/analytics/forecast`. #227
- `0.27.0` · Odczyt budżetu miesiąca przez `GET /api/budget/analytics/monthly-budget`. #229
- `0.28.0` · Opcjonalne okno dochodów w budżecie miesiąca. #233
- `0.29.0` · Odczyt wykresów przez `GET /api/budget/analytics/monthly-budget/charts`. #236
- `0.30.0` · Zbiorczy podgląd i zapis reguł przez `rule-batch-preview` i `rule-batch-save` w analityce budżetu. #242
- `0.31.0` · Szacunek kategorii jako źródło prognozy `category_baseline`. #249
- `0.32.0` · Klucze nierozstrzygniętych transakcji i selektywny odczyt przez `POST /api/budget/analytics/transactions-by-keys`. #247
- `0.33.0` · Lista konfliktów szacunków kategorii w odpowiedzi prognozy. #252
- `0.34.0` · Pole `parent_id` w odpowiedziach kategorii i opcjonalne pole w żądaniach zapisu. #248
- `0.35.0` · Opcjonalna etykieta jednorazowa na adnotacji transakcji. #251
- `0.36.0` · Operacje odczytu i edycji paragonów pod `/api/budget/receipts/`. #238
- `0.37.0` · Odczyt udostępnionego budżetu pod `/api/budget/household/`. #239
- `0.38.0` · Reguły rachunku kontrahenta i opcjonalny powód nieaktywności reguły. #259
- `0.39.0` · Parowanie, odczyt i odwołanie tokenów paragonów oraz opcjonalne źródło wklejonego dokumentu. #262
- `0.40.0` · Przyznanie dostępu, status, synchronizacja i odwołanie dostępu Gmail. #260
- `0.41.0` · Zapis kolorów kategorii głównych i ponowne rozłożenie kolorów. #268
- `0.42.0` · Kolejkowanie synchronizacji Gmail i informacja o ręcznym przekazaniu. #267
- `0.44.0` · Logowanie urządzenia hasłem, anulowanie kodu i alerty o urządzeniach. #269
- `0.45.0` · Preferencje językowe i tłumaczenia kategorii oraz etykiet. #265
- `0.46.0` · Odpowiedź `409 device_token_limit_reached` przy limicie aktywnych urządzeń. #271
- `0.47.0` · Powody błędów Gmail i opcjonalne ponowienie odczytu. #279
- `0.48.0` · Odczyt wystąpień zdarzeń przez `GET /api/calendars/instances`. #282
- `0.49.0` · Limit karty i pole `card_debt` w budżecie miesiąca. #286
- `0.50.0` · Odczyt funkcji serwera przez `GET /api/auth/features` i uprawnień przez `GET /api/me/capabilities`. #288
- `0.51.0` · Opcjonalne pola edycji przy zatwierdzaniu paragonu. #287
- `0.52.0` · Pola dowodu płatności i filtr dowodów w paragonach. #295
- `0.54.0` · Logowanie QR, wymiana tokenu, delegowanie paragonów, odczyty natywne i zarządzanie uprawnieniami. #291
- `0.55.0` · Pole `match_strength` w propozycjach dopasowania. #294
- `0.56.0` · Diagnostyka PDF bez tekstu lub z kilkoma dokumentami. #303
- `0.57.0` · Dopasowanie po identyfikatorze, końcówka karty i wskaźnik braku historii bankowej w okresie. #300
- `0.58.0` · Powiadomienia monitora terminów w odpowiedzi prywatnej skrzynki. #304
- `0.59.0` · Operacje na grupach paragonów pod `/api/budget/receipts/group/`. #317
- `0.60.0` · Podsumowanie powiązanego paragonu w transakcjach i powiązanej transakcji na liście paragonów. #323
- `0.61.0` · Opcjonalna nazwa wyświetlana sprzedawcy rozpoznanego w OCR. #331
- `0.62.0` · Pola wilgotności i baterii łóżeczka w odczycie stanu i zdarzeniach. #332
- `0.63.0` · Operacje `quarantine-dismiss` i `quarantine-dismiss-batch` oraz metadane partii importu. #335
- `0.64.0` · Referencje płatności w harmonogramie i informacje o dopasowaniu w prognozie. #334
- `0.65.0` · Opcjonalny filtr wielu statusów na liście paragonów. #337
- `0.66.0` · Diagnostyka awarii parsera Gmail i zbyt dużego PDF-u z automatycznego wyszukiwania. #338
- `0.67.0` · Wyszukiwanie przez `POST /api/budget/receipts/transaction-search` i ręczny wybór przy zatwierdzaniu. #341
- `0.68.0` · Propozycje dopasowań dla zaokrąglonych obciążeń kartowych i późnych płatności za faktury. #339
- `0.69.0` · Propozycja i zatwierdzanie dołączenia dowodu przez `POST /api/budget/receipts/attach-evidence`. #344
- `0.70.0` · Kandydaci dopasowania walutowego i zapis podstawy zaakceptowanego powiązania. #342
- `0.71.0` · `POST /api/budget/receipts/device-token/transaction-search` oraz `link.transaction_id` przy zatwierdzaniu z tokenem urządzenia. #352
- `0.72.0` · Grupy transakcji bez kategorii z ostatnich 12 miesięcy przez `GET /api/budget/analytics/uncategorised`. Wcześniejszy kontrakt i brak nagłówka zwracają 404. #351
- `0.73.0` · Podgląd zbiorczego zatwierdzania przez `POST /api/budget/receipts/bulk-preview`. Wcześniejszy kontrakt zwraca 404. #361
- `0.74.0` · Sugestie i dołączenie dowodu paragonu dla tokenu urządzenia właściciela. #359
- `0.75.0` · Słaba sugestia podobnej kwoty w PLN z podpisaną różnicą `amount_delta`. Wcześniejszy kontrakt pomija tego kandydata. #356
- `0.76.0` · Parametry `sort` i `include_linked` oraz pola `date_delta_days` i `linked_to` w wyszukiwaniu transakcji paragonu. #363
- `0.77.0` · Wyszukiwanie obciążeń w PLN i ręczne powiązanie dla dokumentu w obcej walucie. #367
- `0.78.0` · Opcjonalne przyczyny dopasowania i maskowane referencje w prognozie. #368
- `0.79.0` · Opcjonalne `review_reason` w szczegółach przekazanego dokumentu. #371
- `0.80.0` · Optional `last_report_date` and `last_evidence_key` for recurring payments, `matched_evidence_key` for forecast matches, and `mortgage_debit_keys` for rent pass-through. #376
- `0.81.0` · Read-only `GET /api/budget/receipts/device-token/group-detail`, advertised by `receipt_device_group_detail` in `GET /api/auth/features`. It requires a modern device token and an active receipt-view grant for its assigned budget. Earlier versions preserve the existing receipt and browser group responses. #385

## Przed UAT

Próba aktualizacji obejmuje kopię SQLite ze schematem `0019` oraz migrację do
`0039`. Migracja `0038` dodaje indeksy dat używane przy dopasowaniu paragonów.
Migracja `0039` przechowuje opcjonalną przyczynę przeglądu przekazania Gmail. #371
Procedura wdrożeniowa opisuje sprawdzanie integralności i wycofanie
migracji z jawną ścieżką bazy i rewizją. [Procedura wdrożeniowa](DEPLOY.md)

A synthetic SQLite fixture passed the `0019` → `0039` migration, downgrade, and re-upgrade on `f53cb9d2`. Integrity and foreign-key checks passed and all three fixture rows were preserved.

### Dla operatora

Po wdrożeniu zleć ponowny odczyt kwalifikujących się dokumentów w oknie
importu. W widoku **Paragony i dowody** wybierz **Ponów parsowanie**
albo użyj poniższego polecenia. #377 Wymaga on aktywnej zgody Gmail i może być ograniczony czasem
oczekiwania między przebiegami. Polecenie kolejkuje zadanie. Wynik sprawdź
w statusie po zakończeniu synchronizacji. Odczyt zachowuje identyfikatory
przekazań oraz dotychczasowe poprawki i zatwierdzenia właściciela.
Dokumenty oznaczone jako zaszyfrowane wymagają czytelnego pliku. #362 #366 #371

```
python -m hestia.budget gmail sync --retry-parse-failed
```

Na wdrożeniu z Docker Compose:

```
docker compose exec hestia python -m hestia.budget gmail sync --retry-parse-failed
```

Audyt historycznych przekazań jest tylko do odczytu i nie ma przełącznika
zapisu. Raportuje kształty wierszy, które przed regułą przeglądu niosły skutki
zaufanego nadawcy: identyfikatory, flagi, daty i liczniki. Wynik nie zawiera
kwot, nazw, adresów ani treści wiadomości. #364

```
python -m hestia.budget gmail audit-forward-trust
```

Opcjonalna ścieżka bazy: `python -m hestia.budget --db PATH gmail audit-forward-trust`.

Scenariusze dla właściciela są zebrane w [liście kontrolnej UAT](uat/v2.0.0-checklist.md).
