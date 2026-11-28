# mmap() vs read() — Memory-Mapped File Performance Demo

Bu layihə "Memory-Mapped File Performance Analysis" tədqiqatının praktiki demosudur. Eyni məlumatı iki yolla oxuyub müqayisə edir:

- **read()**: hər çağırış bir system call edir. Kernel datanı page cache-dən bizim buferə **kopyalayır**.
- **mmap()**: fayl prosesin virtual yaddaşına "yapışdırılır". Proqram yaddaşı birbaşa oxuyur, OS səhifələri lazım olduqca yükləyir (**zero-copy**, lazy loading).

Hər iki reader eyni işi görür və eyni **checksum** qaytarır. Bu, nəticənin düzgün olduğunu sübut edir.

## Fayllar

| Fayl | Nə edir |
|---|---|
| `common.py` | Dataset formatı: hər record 1024 bayt (id + value + payload) |
| `gen_data.py` | small / medium / large binar faylları yaradır |
| `readers.py` | 3 test üçün `read` və `mmap` versiyaları |
| `worker.py` | Bir ölçməni **ayrı prosesdə** aparır: vaxt, page fault, RSS |
| `bench.py` | Bütün testləri işlədir, cədvəl çap edir, CSV/JSON/HTML saxlayır |
| `report.py` | `results/report.html` qrafikli hesabatını qurur |

## Testlər

1. **Sequential scan**: bütün faylı əvvəldən axıra oxuyur.
2. **Hot region**: faylın 5%-lik hissəsini 5 dəfə oxuyur. 1-ci keçid "cold", sonrakılar RAM-dan gəlir.
3. **Sparse access**: 100 000 təsadüfi yerdən bir dəyər oxuyur. read() üçün bu, hər dəfə seek və read deməkdir.

## İşə salmaq

Heç bir əlavə paket lazım deyil, yalnız Python 3.

```bash
python3 gen_data.py
```

Default ölçülər: small = 1 MiB, medium = 1 GiB, large = 4 GiB. Məqalədə large 64 GiB-dır, amma laptop üçün çox böyükdür. Ölçünü dəyişmək üçün:

```bash
python3 gen_data.py --large-gb 8
```

Benchmark-ı işə salın:

```bash
python3 bench.py
```

Hesabatı açın:

```bash
open results/report.html
```

### Faydalı variantlar

Yalnız bir test, canlı demo üçün:

```bash
python3 bench.py --tests sparse --datasets large
```

**Cold cache**: hər ölçmədən əvvəl OS page cache-i təmizləyir (`sudo purge`). Major page fault-ları və disk oxumasını görmək üçündür:

```bash
python3 bench.py --cold --repeat 1
```

## Ölçülən göstəricilər

- **Time / Throughput**: sürət.
- **Minor / Major page faults**: mmap-da səhifə ilk dəfə toxunulanda baş verir. Minor fault-da səhifə artıq cache-dədir, major fault-da diskdən oxunur.
- **System calls**: read() minlərlə çağırış edir, mmap isə 1.
- **Peak RSS**: prosesin RAM istifadəsi. mmap-da oxunan fayl səhifələri RSS-ə daxil olur.
- **Kernel CPU time**: kernel-də keçən vaxt, yəni kopyalama və syscall xərci.

## Demo ssenarisi (təqdimat üçün)

1. Slaydlarda nəzəriyyəni göstərin: page fault, kernel ilə user buffer fərqi.
2. Terminalda `python3 bench.py --tests sequential --datasets large` işə salın. Hər iki checksum `OK` çıxır, mmap isə bir neçə dəfə sürətlidir.
3. `report.html` faylını açın və tab-ları gəzin:
   - **System calls**: read() üçün 200 000, mmap üçün 1.
   - **Minor page faults**: mmap-ın lazy loading-i görünür.
   - **Hot region** qrafiki: mmap-ın 1-ci keçidi yavaşdır (page fault), sonrakı keçidlər isə çox sürətlidir.
4. Dürüst nəticəni də deyin: **çox kiçik faylda (1 MiB) mmap daha yavaşdır**, çünki faylı map etməyin öz xərci var. Həmçinin mmap RSS-i artırır.

> Qeyd: Python interpretatorun öz xərcini əlavə edir, ona görə rəqəmlər C-dəkindən fərqli olacaq. Amma read və mmap arasındakı **fərq** və trendlər eyni qalır.
