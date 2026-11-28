# Demo: Linux və Windows-da göstərmək

Kod eynidir: `memory_mapped_experiment.py`. Əlavə paket lazım deyil, yalnız Python 3.9+ kifayətdir. Hər əməliyyat sistemində eyni əmri işlədirsiniz, yalnız yaddaşı ölçmək üsulu fərqlidir.

| | Linux | Windows | macOS |
|---|---|---|---|
| Page faults | minor + major (`getrusage`) | yalnız ümumi say (`GetProcessMemoryInfo`) | minor + major |
| RSS / VSZ | `/proc/self/statm` | working set + `VirtualQuery` | `task_info` |
| Address space | `/proc/self/smaps` | `VirtualQuery` + `QueryWorkingSetEx` | `vmmap` |
| `--cold` (cache təmizləmə) | ✓ (`sudo`) | ✗ | ✓ (`sudo purge`) |

---

## Linux (Ubuntu)

1. Terminalı açın və Python-u yoxlayın:

```bash
python3 --version
```

2. Layihə qovluğuna keçin və testi işə salın (təxminən 10 saniyə):

```bash
python3 memory_mapped_experiment.py
```

3. Hesabatı açın:

```bash
xdg-open index.html
```

4. **Cold cache demo.** Bu rejim page cache-i təmizləyir, ona görə major page fault-lar görünür. `sudo` parolu soruşacaq:

```bash
python3 memory_mapped_experiment.py --cold --repeat 1
```

5. **Linux-a xas əlavə.** mmap edilmiş faylı birbaşa kernel-in özündən göstərmək üçün əvvəl Python-da faylı map edin:

```bash
python3 -c "import mmap,os;f=open('mmap_test_data/dataset_256MB.bin','rb');m=mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ);print(os.getpid());input('Enter...')"
```

Sonra ikinci terminalda çıxan PID ilə bu əmri işlədin. Faylın prosesin yaddaşında hansı ünvanda olduğunu göstərir:

```bash
grep dataset /proc/<PID>/maps
```

> Linux kompüteriniz yoxdursa, Windows-da **WSL** istifadə edin: PowerShell-də `wsl --install` yazın və sonra Ubuntu-nu açın. Başqa variant VirtualBox-da Ubuntu-dur.

---

## Windows

1. Python-u https://www.python.org/downloads/ saytından yükləyin. Quraşdırarkən **"Add python.exe to PATH"** seçimini işarələyin.

2. Layihə qovluğunda PowerShell açın: qovluqda Shift + sağ klik edib **"Open PowerShell window here"** seçin.

3. Testi işə salın:

```powershell
py memory_mapped_experiment.py
```

4. Hesabatı açın:

```powershell
start index.html
```

**Windows-da fərqlər:**
- Page fault-lar minor və major deyə ayrılmır, yalnız ümumi sayı göstərilir.
- `--cold` rejimi işləmir. Cache-i təmizləmək üçün kompüteri yenidən başladın və testi dərhal işə salın.
- Address-space diaqramında yalnız mapped file üçün RAM-da olan hissə (resident) ölçülür. Digər bölgələrdə "n/a" görünür.

---

## Hər üç sistemdə avtomatik (GitHub Actions)

Kompüteriniz olmasa belə, GitHub kodu Ubuntu, Windows və macOS serverlərində özü işlədə bilər.

1. `.github/workflows/experiment.yml` faylını repoya eyni qovluq yolu ilə yükləyin.
2. GitHub-da **Actions** tabını açın. Hər push-dan sonra 3 iş (job) avtomatik başlayır.
3. İşlər bitəndən sonra səhifənin aşağısındakı **Artifacts** bölməsindən `report-ubuntu-latest`, `report-windows-latest` və `report-macos-latest` fayllarını yükləyin. Hər birinin içində o sistemin `index.html` hesabatı var.

Təqdimatda bu 3 hesabatı yan-yana göstərə bilərsiniz: eyni kod, 3 fərqli əməliyyat sistemi.

---

## Təqdimat ssenarisi (5 dəqiqə)

1. **Nəzəriyyə (slaydlar):** page fault, lazy loading, kernel buffer ilə user buffer fərqi.
2. **Linux-da canlı demo:** `python3 memory_mapped_experiment.py`. Terminalda nəticələr bir-bir çıxır və bütün checksum-lar `OK` olur.
3. **Hesabat (`index.html`):**
   - Benchmark-da System calls tab-ı: read() üçün minlərlə çağırış, mmap üçün 1.
   - Lazy loading qrafiki: VSZ dərhal böyüyür, RSS isə yavaş-yavaş artır.
   - Address space diaqramı: mapped file-ın yalnız 10%-i RAM-dadır.
4. **Windows-da eyni kod:** `py memory_mapped_experiment.py`. Nəticələr fərqli olsa da, trend eynidir.
5. **Nəticə:** mmap təkrar oxumada (hot region) və çox kiçik parçalarla oxumada qalib gəlir. Çox kiçik oxumada isə map etməyin xərci səbəbindən uduzur. Bunun qarşılığında RSS daha çox olur.
