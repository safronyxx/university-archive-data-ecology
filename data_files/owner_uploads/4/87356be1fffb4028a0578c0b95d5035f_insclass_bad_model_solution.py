import warnings

import numpy as np
import pandas as pd

from sklearn.compose import ColumnTransformer
from sklearn.exceptions import ConvergenceWarning
from sklearn.impute import SimpleImputer
from sklearn.metrics import accuracy_score, roc_auc_score
from sklearn.model_selection import StratifiedShuffleSplit
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler


# Игнорируем предупреждение о том, что модель обучается только 3 эпохи.
warnings.filterwarnings("ignore", category=ConvergenceWarning)


# ============================================================
# 1. НАСТРОЙКИ И ПУТИ К ФАЙЛАМ
# ============================================================

TRAIN_PATH = "insclass_train.csv"
TEST_PATH = "insclass_test.csv"
SUBMISSION_PATH = "insclass_submission.csv"

# Настройки выбранной конфигурации с минимальным средним ROC-AUC.
MODEL_RANDOM_STATE = 12
SPLIT_RANDOM_STATE = 2026
N_SPLITS = 10
VALIDATION_SIZE = 0.2

BATCH_SIZE = 512
ALPHA = 100
LEARNING_RATE = 0.015
EPOCHS = 3


# ============================================================
# 2. ЗАГРУЗКА ДАННЫХ
# ============================================================

print("ЗАГРУЗКА ДАННЫХ")

train_df = pd.read_csv(TRAIN_PATH, low_memory=False)
test_df = pd.read_csv(TEST_PATH, low_memory=False)

if "target" not in train_df.columns:
    raise ValueError("В insclass_train.csv отсутствует столбец target.")

if "id" not in test_df.columns:
    raise ValueError("В insclass_test.csv отсутствует столбец id.")

if test_df["id"].duplicated().any():
    raise ValueError("В insclass_test.csv обнаружены повторяющиеся id.")

y = train_df["target"].astype(int)

if set(y.unique()) != {0, 1}:
    raise ValueError("В target должны присутствовать оба класса: 0 и 1.")

# id не используется как признак. В обучающем файле его нет.
X = train_df.drop(columns=["target"]).copy()
X_test = test_df.drop(columns=["id"]).copy()

# Проверяем, что в train и test представлен одинаковый набор признаков.
missing_in_test = [column for column in X.columns if column not in X_test.columns]
extra_in_test = [column for column in X_test.columns if column not in X.columns]

if missing_in_test or extra_in_test:
    raise ValueError(
        "Наборы признаков train и test различаются.\n"
        f"Отсутствуют в test: {missing_in_test}\n"
        f"Лишние в test: {extra_in_test}"
    )

# Сохраняем такой же порядок признаков, как в обучающем наборе.
X_test = X_test[X.columns].copy()

print("Размер обучающих признаков:", X.shape)
print("Размер тестовых признаков:", X_test.shape)
print("Распределение target:")
print(y.value_counts(normalize=True).sort_index())


# ============================================================
# 3. ПОДГОТОВКА ПРИЗНАКОВ
# ============================================================

cat_cols = [
    "variable_1",
    "variable_5",
    "variable_20",
    "variable_21",
    "variable_22",
    "variable_28",
]

cat_cols = [column for column in cat_cols if column in X.columns]

# Все остальные признаки приводим к числовому формату.
for column in X.columns:
    if column not in cat_cols:
        X[column] = pd.to_numeric(X[column], errors="coerce")
        X_test[column] = pd.to_numeric(X_test[column], errors="coerce")

# Удаляем признаки, которые полностью пустые в обучающем наборе.
# Проверка выполняется только по train, без использования target из test.
empty_cols = X.columns[X.isna().all()].tolist()

if empty_cols:
    print("Полностью пустые признаки удалены:", empty_cols)
    X = X.drop(columns=empty_cols)
    X_test = X_test.drop(columns=empty_cols)

# Категориальные признаки приводим к строкам.
# Новые категории в test будут обработаны через handle_unknown="ignore".
cat_cols = [column for column in cat_cols if column in X.columns]

for column in cat_cols:
    X[column] = X[column].fillna("missing").astype(str)
    X_test[column] = X_test[column].fillna("missing").astype(str)

num_cols = [column for column in X.columns if column not in cat_cols]

print("Количество числовых признаков:", len(num_cols))
print("Количество категориальных признаков:", len(cat_cols))


# ============================================================
# 4. СОЗДАНИЕ ВЫБРАННОЙ МОДЕЛИ
# ============================================================

def make_model():
    """Создает новый pipeline с параметрами выбранной конфигурации."""

    numeric_transformer = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median", add_indicator=True)),
            ("scaler", StandardScaler(with_mean=False)),
        ]
    )

    categorical_transformer = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="constant", fill_value="missing")),
            ("onehot", OneHotEncoder(handle_unknown="ignore")),
        ]
    )

    preprocessor = ColumnTransformer(
        transformers=[
            ("num", numeric_transformer, num_cols),
            ("cat", categorical_transformer, cat_cols),
        ]
    )

    classifier = MLPClassifier(
        hidden_layer_sizes=(1,),
        activation="tanh",
        solver="sgd",
        alpha=ALPHA,
        batch_size=BATCH_SIZE,
        learning_rate="constant",
        learning_rate_init=LEARNING_RATE,
        momentum=0.0,
        max_iter=EPOCHS,
        shuffle=True,
        early_stopping=False,
        random_state=MODEL_RANDOM_STATE,
    )

    return Pipeline(
        steps=[
            ("preprocessing", preprocessor),
            ("model", classifier),
        ]
    )


# ============================================================
# 5. ПРОВЕРКА НА 10 РАЗБИЕНИЯХ TRAIN
# ============================================================

print("\nПРОВЕРКА ВЫБРАННОЙ МОДЕЛИ")

splitter = StratifiedShuffleSplit(
    n_splits=N_SPLITS,
    test_size=VALIDATION_SIZE,
    random_state=SPLIT_RANDOM_STATE,
)

validation_results = []

for split_number, (train_idx, valid_idx) in enumerate(splitter.split(X, y), start=1):
    model = make_model()

    X_train = X.iloc[train_idx]
    X_valid = X.iloc[valid_idx]
    y_train = y.iloc[train_idx]
    y_valid = y.iloc[valid_idx]

    model.fit(X_train, y_train)

    # Для ROC-AUC используем непрерывные вероятности класса 1,
    # а не бинарные результаты model.predict().
    valid_scores = model.predict_proba(X_valid)[:, 1]
    valid_classes = model.predict(X_valid)

    auc = roc_auc_score(y_valid, valid_scores)
    accuracy = accuracy_score(y_valid, valid_classes)

    validation_results.append(
        {
            "split": split_number,
            "roc_auc": auc,
            "accuracy": accuracy,
            "predicted_positive_rate": np.mean(valid_classes == 1),
        }
    )

    print(
        f"Разбиение {split_number:02d}: "
        f"ROC-AUC = {auc:.6f}; accuracy = {accuracy:.6f}"
    )

validation_df = pd.DataFrame(validation_results)

print("\nИТОГИ ВАЛИДАЦИИ")
print(f"Средний ROC-AUC: {validation_df['roc_auc'].mean():.6f}")
print(f"Стандартное отклонение ROC-AUC: {validation_df['roc_auc'].std():.6f}")
print(f"Минимальный ROC-AUC: {validation_df['roc_auc'].min():.6f}")
print(f"Максимальный ROC-AUC: {validation_df['roc_auc'].max():.6f}")
print(f"Количество разбиений с ROC-AUC < 0.5: {(validation_df['roc_auc'] < 0.5).sum()}/{N_SPLITS}")
print(f"Средняя accuracy: {validation_df['accuracy'].mean():.6f}")

validation_df.to_csv("insclass_validation_results.csv", index=False)


# ============================================================
# 6. ОБУЧЕНИЕ НА ВСЕМ TRAIN И ПРОГНОЗ ДЛЯ TEST
# ============================================================

print("\nОБУЧЕНИЕ ФИНАЛЬНОЙ МОДЕЛИ НА ВСЕМ TRAIN")

final_model = make_model()
final_model.fit(X, y)

print("ПОЛУЧЕНИЕ ПРОГНОЗОВ ДЛЯ TEST")

test_scores = final_model.predict_proba(X_test)[:, 1]

if not np.isfinite(test_scores).all():
    raise ValueError("В прогнозах обнаружены NaN или бесконечные значения.")

# Не округляем вероятности и не переводим их в классы 0/1:
# для ROC-AUC важен порядок оценок объектов.
submission = pd.DataFrame(
    {
        "id": test_df["id"],
        "target": test_scores,
    }
)

submission = submission[["id", "target"]]
submission.to_csv(SUBMISSION_PATH, index=False)

print("\nФАЙЛ РЕШЕНИЯ СОХРАНЕН:", SUBMISSION_PATH)
print("Размер итогового файла:", submission.shape)
print("Названия столбцов:", submission.columns.tolist())
print("Минимальная оценка target:", submission["target"].min())
print("Максимальная оценка target:", submission["target"].max())
print("Количество уникальных оценок:", submission["target"].nunique())
print("\nПЕРВЫЕ 5 СТРОК РЕШЕНИЯ")
print(submission.head())

print("\nРАБОТА ЗАВЕРШЕНА")
