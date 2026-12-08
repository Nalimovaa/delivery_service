# docker compose exec web python manage.py test delivery.tests.test_non_functional

import time
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework import status

from core.models import BusinessElement, AccessRolesRules
from users.models import User, Role, UserRole, Session
import jwt
from django.conf import settings
from delivery.services.tariffs import CDEKTariffService
from delivery.services.locations import CDEKDeliveryPointService
from delivery.models import CDEKCity, CDEKTariff, CdekDelivery, CdekDeliveryStatusHistory, OrderDelivery
from delivery.views import CdekWebhookOrderStatusView



class NonFunctionalRequirementsTests(TestCase):
    """Тесты проверки нефункциональных требований: производительности и надёжности."""

    def setUp(self):
        self.client = APIClient()
        self.role_user, _ = Role.objects.get_or_create(name="User")
        self.role_seller, _ = Role.objects.get_or_create(name="Seller")

        elem_setting, _ = BusinessElement.objects.get_or_create(name="ShopDeliverySetting")
        elem_cart, _ = BusinessElement.objects.get_or_create(name="Cart")

        AccessRolesRules.objects.get_or_create(
            role=self.role_seller, element=elem_setting, defaults={"read_permission": True}
        )
        AccessRolesRules.objects.get_or_create(
            role=self.role_user, element=elem_cart, defaults={"read_permission": True, "create_permission": True}
        )

        self.user = User.objects.create_user(
            email="perf_test@example.com",
            password="StrongPassword123",
            first_name="Тест",
            last_name="Тестов",
            middle_name="Тестович",
            phone_number="+79991234567",
            location_to="Самара",
            location_to_region="Самарская область",
        )
        UserRole.objects.create(user=self.user, role=self.role_user)
        UserRole.objects.create(user=self.user, role=self.role_seller)

        token = jwt.encode(
            {"user_id": self.user.id},
            settings.SECRET_KEY,
            algorithm="HS256",
        )
        Session.objects.create(user=self.user, token=token, is_active=True)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        # Заполняем Redis тестовыми данными (имитация прогретого кэша)
        cache.set(
            CDEKTariffService.CACHE_KEY,
            [
                {
                    "tariff_code": 137,
                    "tariff_name": "Посылка склад-склад",
                    "delivery_mode": 4,
                    "delivery_mode_name": "Склад-склад",
                    "weight_min": "0.000",
                    "weight_max": "30.000",
                    "length_max": 150,
                    "width_max": 150,
                    "height_max": 150,
                }
            ],
            timeout=3600,
        )
        cache.set(
            CDEKDeliveryPointService.CACHE_KEY,
            [
                {
                    "code": "SAM12",
                    "name": "На Стара-Загора",
                    "uuid": "550e8400-e29b-41d4-a716-446655440000",
                    "type": "PVZ",
                    "owner_code": "cdek",
                    "status": "ACTIVE",
                    "is_handout": True,
                    "is_reception": True,
                    "allowed_cod": True,
                    "country_code": "RU",
                    "region_code": 63,
                    "region": "Самарская область",
                    "city_code": 430,
                    "city": "Самара",
                    "postal_code": "443114",
                    "address": "ул. Стара-Загора, 130",
                    "address_full": "Россия, Самарская область, Самара, ул. Стара-Загора, 130",
                    "longitude": 50.23,
                    "latitude": 53.24,
                    "city_uuid": "550e8400-e29b-41d4-a716-446655440001",
                }
            ],
            timeout=3600,
        )

    def tearDown(self):
        cache.clear()

    def test_cached_endpoints_response_time_under_100ms(self):
        """Проверка требования производительности: отклик кэшированных справочников < 100 мс."""
        from django.urls import reverse
        url = reverse("cdek-tariffs-list")

        # Прогрев
        self.client.get(url)

        durations_ms = []
        for _ in range(30):
            start = time.perf_counter()
            response = self.client.get(url)
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            durations_ms.append(elapsed_ms)

        durations_ms.sort()
        p95_ms = durations_ms[int(len(durations_ms) * 0.95) - 1]
        print(f"\n[PERF] p95 response time for {url}: {p95_ms:.2f} ms")
        self.assertLess(p95_ms, 100.0, f"p95 время отклика составило {p95_ms:.2f} мс, ожидалось < 100 мс")

    def test_rbac_denies_unauthorized_access(self):
        """Проверка требования безопасности: отказ в доступе при отсутствии токена."""
        from django.urls import reverse
        url = reverse("delivery-points-list")

        anon_client = APIClient()
        response = anon_client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


import time
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

import jwt
from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from core.models import AccessRolesRules, BusinessElement
from delivery.exceptions import CDEKApiError
from delivery.models import CDEKTariff, CdekDelivery, CdekDeliveryStatusHistory, OrderDelivery
from delivery.schemas.order import (
    CDEKOrderCreateRequestSchema,
    CDEKOrderCreateResponseSchema,
    CDEKOrderEntitySchema,
    CDEKOrderResponseSchema,
    CdekDeleteOrderResponseSchema,
    CdekOrderEntitySchema,
    CdekOrderRequestSchema,
)
from delivery.schemas.tariffs import TariffCalculationResponseSchema
from delivery.services.locations import CDEKCityService
from delivery.services.tariffs import CDEKTariffService
from order.enams import OrderDeliveryStatus
from order.models import Order, ReturnRequest
from product.models import Product, UniqueProduct
from seller.models import CDEKShopDeliverySetting, Shop
from users.models import Role, Session, User, UserRole


class FullSystemTestSuite(TestCase):
    """Комплексный набор функциональных и нефункциональных тестов маркетплейса."""

    def setUp(self):
        self.client = APIClient()

        # 1. Роли и правила доступа (RBAC)
        self.role_user, _ = Role.objects.get_or_create(name="User")
        self.role_seller, _ = Role.objects.get_or_create(name="Seller")

        elements = {}
        for name in ["User", "Shop", "Product", "UniqueProduct", "Cart", "Order", "ReturnRequest", "ShopDeliverySetting"]:
            elements[name], _ = BusinessElement.objects.get_or_create(name=name)

        AccessRolesRules.objects.get_or_create(
            role=self.role_user,
            element=elements["Cart"],
            defaults={"read_permission": True, "create_permission": True, "update_permission": True, "delete_permission": True},
        )
        AccessRolesRules.objects.get_or_create(
            role=self.role_user,
            element=elements["Order"],
            defaults={"read_permission": True, "create_permission": True, "update_permission": True, "delete_permission": True},
        )
        AccessRolesRules.objects.get_or_create(
            role=self.role_user,
            element=elements["ReturnRequest"],
            defaults={"read_permission": True, "create_permission": True},
        )
        AccessRolesRules.objects.get_or_create(
            role=self.role_seller,
            element=elements["ShopDeliverySetting"],
            defaults={"read_permission": True, "create_permission": True, "delete_permission": True},
        )

        # 2. Тестовые пользователи
        self.buyer = User.objects.create_user(
            email="buyer1@example.com",
            password="StrongPassword123",
            first_name="Иван",
            last_name="Иванов",
            middle_name="Иванович",
            phone_number="+79991112233",
            location_to="Самара",
            location_to_region="Самарская область",
        )
        UserRole.objects.create(user=self.buyer, role=self.role_user)
        UserRole.objects.create(user=self.buyer, role=self.role_seller)

        self.other_buyer = User.objects.create_user(
            email="buyer2@example.com",
            password="StrongPassword123",
            first_name="Пётр",
            last_name="Петров",
            middle_name="Петрович",
            phone_number="+79994445566",
            location_to="Москва",
            location_to_region="Москва",
        )
        UserRole.objects.create(user=self.other_buyer, role=self.role_user)

        self.token = jwt.encode({"user_id": self.buyer.id}, settings.SECRET_KEY, algorithm="HS256")
        Session.objects.create(user=self.buyer, token=self.token, is_active=True)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")

        # 3. Тариф и кэш справочников Redis
        self.tariff = CDEKTariff.objects.create(
            tariff_code=139,
            tariff_name="Посылка дверь-дверь",
            delivery_mode=1,
            delivery_mode_name="дверь-дверь",
            weight_min=Decimal("0.000"),
            weight_max=Decimal("30.000"),
            length_max=150,
            width_max=150,
            height_max=150,
            is_active=True,
        )
        cache.set(
            CDEKTariffService.CACHE_KEY,
            [
                {
                    "tariff_code": 139,
                    "tariff_name": "Посылка дверь-дверь",
                    "delivery_mode": 1,
                    "delivery_mode_name": "дверь-дверь",
                    "weight_min": "0.000",
                    "weight_max": "30.000",
                    "length_max": 150,
                    "width_max": 150,
                    "height_max": 150,
                }
            ],
            timeout=3600,
        )

        CDEKCity.objects.create(
            code=430,
            city_uuid="550e8400-e29b-41d4-a716-446655440001",
            city="Самара",
            region="Самарская область",
            country_code="RU",
            country="Россия",
            payment_limit=Decimal("0.000"),
            is_active=True,
        )
        CDEKCity.objects.create(
            code=44,
            city_uuid="550e8400-e29b-41d4-a716-446655440002",
            city="Москва",
            region="Москва",
            country_code="RU",
            country="Россия",
            payment_limit=Decimal("0.000"),
            is_active=True,
        )

        cache.set(
            CDEKCityService.CACHE_KEY,
            [
                {
                    "code": 430,
                    "city_uuid": "550e8400-e29b-41d4-a716-446655440001",
                    "city": "Самара",
                    "region": "Самарская область",
                    "country": "Россия",
                    "sub_region": None,
                },
                {
                    "code": 44,
                    "city_uuid": "550e8400-e29b-41d4-a716-446655440002",
                    "city": "Москва",
                    "region": "Москва",
                    "country": "Россия",
                    "sub_region": None,
                },
            ],
            timeout=3600,
        )
        cache.set("cdek:postal_codes:430", ["443114", "443001"], timeout=3600)
        cache.set("cdek:postal_codes:44", ["101000"], timeout=3600)

        # 4. Магазины и товары
        self.shop1 = Shop.objects.create(
            name="Магазин 1",
            owner=self.buyer,
            location_from="Самара",
            location_from_region="Самарская область",
            address="ул. Ленина, 1",
            phone_number="+79990001122",
            postal_code="443001",
            carrier=1,
        )
        CDEKShopDeliverySetting.objects.create(shop=self.shop1, tariff=self.tariff)

        self.shop2 = Shop.objects.create(
            name="Магазин 2",
            owner=self.other_buyer,
            location_from="Москва",
            location_from_region="Москва",
            address="ул. Тверская, 10",
            phone_number="+79990003344",
            postal_code="101000",
            carrier=1,
        )
        CDEKShopDeliverySetting.objects.create(shop=self.shop2, tariff=self.tariff)

        prod1 = Product.objects.create(name="Кроссовки", shop=self.shop1)
        self.variant1 = UniqueProduct.objects.create(
            product=prod1, ware_key="SKU-001", price=Decimal("3000.00"), color="Чёрный", size="42", height=10, length=30, width=20, weight=800, stock=5
        )
        prod2 = Product.objects.create(name="Футболка", shop=self.shop2)
        self.variant2 = UniqueProduct.objects.create(
            product=prod2, ware_key="SKU-002", price=Decimal("1500.00"), color="Белый", size="L", height=5, length=25, width=20, weight=300, stock=5
        )

    def tearDown(self):
        cache.clear()

    def test_01_register_and_login_success_and_wrong_password(self):
        """Сценарии 1-3: регистрация, успешная авторизация и отказ при неверном пароле."""
        anon = APIClient()
        reg_resp = anon.post(
            "/api/users/register/",
            {
                "email": "newuser@example.com",
                "first_name": "Анна",
                "last_name": "Смирнова",
                "middle_name": "Олеговна",
                "phone_number": "89997778899",
                "location_to": "Самара",
                "password": "Password123",
                "password_repeat": "Password123",
            },
            format="json",
        )
        self.assertEqual(reg_resp.status_code, status.HTTP_201_CREATED)

        login_ok = anon.post("/api/users/login/", {"email": "newuser@example.com", "password": "Password123"}, format="json")
        self.assertEqual(login_ok.status_code, status.HTTP_200_OK)
        self.assertIn("token", login_ok.data)

        login_fail = anon.post("/api/users/login/", {"email": "newuser@example.com", "password": "WrongPassword"}, format="json")
        self.assertEqual(login_fail.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_02_access_control_without_token_and_foreign_order(self):
        """Сценарии 4-5: отказ без токена и запрет доступа к чужому заказу."""
        anon = APIClient()
        resp_no_token = anon.get("/api/cart/")
        self.assertEqual(resp_no_token.status_code, status.HTTP_401_UNAUTHORIZED)

        foreign_order = Order.objects.create(owner=self.other_buyer)
        resp_foreign = self.client.get(f"/api/orders/{foreign_order.id}/")
        self.assertEqual(resp_foreign.status_code, status.HTTP_404_NOT_FOUND)

    def test_03_cart_and_order_validation_errors(self):
        """Сценарии 6-8: добавление в корзину, пустая корзина и нехватка остатка."""
        empty_resp = self.client.post("/api/orders/", {"selected_tariffs": {"1": 139}, "delivery_data": {}}, format="json")
        self.assertEqual(empty_resp.status_code, status.HTTP_400_BAD_REQUEST)

        add_resp = self.client.post("/api/cart/items/", {"unique_product": self.variant1.id, "amount": 10}, format="json")
        self.assertEqual(add_resp.status_code, status.HTTP_201_CREATED)

        stock_resp = self.client.post(
            "/api/orders/",
            {
                "selected_tariffs": {str(self.shop1.id): 139},
                "delivery_data": {str(self.shop1.id): {"address_to": "ул. Стара-Загора, 130", "postal_code_to": "443114"}},
            },
            format="json",
        )
        self.assertEqual(stock_resp.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("delivery.adapters.cdek.CDEKAdapter.calculate_delivery")
    def test_04_delivery_calculation_and_unavailable_tariff(self, mock_calc):
        """Сценарии 9-10: расчёт стоимости доставки и ошибка при недоступном тарифе."""
        self.client.post("/api/cart/items/", {"unique_product": self.variant1.id, "amount": 1}, format="json")

        mock_calc.return_value = TariffCalculationResponseSchema(
            delivery_sum=Decimal("350.00"),
            period_min=1,
            period_max=2,
            weight_calc=800,
            total_sum=Decimal("350.00"),
            currency="RUB",
        )
        ok_resp = self.client.post("/api/delivery/calculate/", {"selected_tariffs": {str(self.shop1.id): 139}},
                                   format="json")
        self.assertEqual(ok_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(ok_resp.data["delivery_sum"]), Decimal("350.00"))

        bad_tariff_resp = self.client.post("/api/delivery/calculate/", {"selected_tariffs": {str(self.shop1.id): 999}},
                                           format="json")
        self.assertEqual(bad_tariff_resp.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(bad_tariff_resp.data["shops"][0]["error"])

    @patch("delivery.kafka.producers.KafkaProducer.send")
    @patch("delivery.adapters.cdek.CDEKAdapter.get_order_uuid")
    @patch("delivery.adapters.cdek.CDEKAdapter.create_delivery")
    @patch("delivery.adapters.cdek.CDEKAdapter.calculate_delivery")
    def test_05_multi_shop_order_and_partial_failure_rollback(self, mock_calc, mock_create, mock_get_uuid, mock_kafka):
        """Сценарии 11 и 13: заказ из 2 магазинов (сплитование) и откат при частичной ошибке."""
        self.client.post("/api/cart/items/", {"unique_product": self.variant1.id, "amount": 1}, format="json")
        self.client.post("/api/cart/items/", {"unique_product": self.variant2.id, "amount": 1}, format="json")

        mock_calc.return_value = TariffCalculationResponseSchema(
            delivery_sum=Decimal("400.00"), period_min=1, period_max=3, weight_calc=800, total_sum=Decimal("400.00"),
            currency="RUB"
        )
        mock_get_uuid.return_value = CDEKOrderResponseSchema(
            entity=CDEKOrderEntitySchema(uuid="11111111-1111-1111-1111-111111111111", statuses=[]),
            requests=[],
        )

        # 1. Частичный сбой: 1-й магазин успешен, 2-й падает с ошибкой API -> откат БД
        mock_create.side_effect = [
            CDEKOrderCreateResponseSchema(
                entity={"uuid": "11111111-1111-1111-1111-111111111111"},
                requests=[
                    CDEKOrderCreateRequestSchema(request_uuid="req-1", type="CREATE", date_time="2026-10-01T10:00:00Z",
                                                 state="ACCEPTED")],
            ),
            CDEKApiError(status_code=502, message="CDEK gateway error"),
        ]
        payload = {
            "selected_tariffs": {str(self.shop1.id): 139, str(self.shop2.id): 139},
            "delivery_data": {
                str(self.shop1.id): {"address_to": "ул. Стара-Загора, 130", "postal_code_to": "443114"},
                str(self.shop2.id): {"address_to": "ул. Стара-Загора, 130", "postal_code_to": "443114"},
            },
        }
        with self.assertRaises(CDEKApiError):
            self.client.post("/api/orders/", payload, format="json")

        self.assertEqual(Order.objects.count(), 0)
        self.variant1.refresh_from_db()
        self.assertEqual(self.variant1.stock, 5)

        # 2. Успешное оформление заказа из двух магазинов
        mock_create.side_effect = [
            CDEKOrderCreateResponseSchema(
                entity={"uuid": "11111111-1111-1111-1111-111111111111"},
                requests=[
                    CDEKOrderCreateRequestSchema(request_uuid="req-1", type="CREATE", date_time="2026-10-01T10:00:00Z",
                                                 state="ACCEPTED")],
            ),
            CDEKOrderCreateResponseSchema(
                entity={"uuid": "22222222-2222-2222-2222-222222222222"},
                requests=[
                    CDEKOrderCreateRequestSchema(request_uuid="req-2", type="CREATE", date_time="2026-10-01T10:00:01Z",
                                                 state="ACCEPTED")],
            ),
        ]
        ok_order = self.client.post("/api/orders/", payload, format="json")
        self.assertEqual(ok_order.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(OrderDelivery.objects.count(), 2)

    @patch("delivery.adapters.cdek.CDEKAdapter.pre_calculate_delivery")
    def test_06_cdek_api_unavailable_graceful_handling(self, mock_pre_calc):
        """Сценарий 12: корректная обработка недоступности API СДЭК при предварительном расчёте."""
        self.client.post("/api/cart/items/", {"unique_product": self.variant1.id, "amount": 1}, format="json")
        mock_pre_calc.side_effect = CDEKApiError(status_code=503, message="Service Unavailable")

        resp = self.client.post("/api/delivery/pre-calculate/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn("503", resp.data[0]["error"])

    @patch.object(CdekWebhookOrderStatusView, "ALLOWED_IPS", ["127.0.0.1"])
    def test_07_duplicate_webhook_idempotency_and_return_request(self):
        """Сценарии 14 и 16: идемпотентность повторного вебхука и оформление возврата."""
        order = Order.objects.create(owner=self.buyer)
        od = OrderDelivery.objects.create(order=order, shop=self.shop1, delivery_type=1,
                                          status=OrderDeliveryStatus.CONFIRMED)
        cdek_del = CdekDelivery.objects.create(
            order_delivery=od,
            tariff_code=139,
            delivery_mode=1,
            location_from="Самара",
            location_from_region="Самарская область",
            location_to="Самара",
            location_to_region="Самарская область",
            cdek_uuid="33333333-3333-3333-3333-333333333333",
            shipment_track_id=1109964645,
            stock_status=2,
        )

        webhook_payload = {
            "uuid": "33333333-3333-3333-3333-333333333333",
            "attributes": {
                "cdek_number": 1109964645,
                "code": "4",
                "status_date_time": "2026-10-02T12:00:00Z",
                "name": "Вручен",
                "city": "Самара",
            },
        }
        anon = APIClient()
        r1 = anon.post("/api/delivery/webhooks/cdek/order-status/", webhook_payload, format="json",
                       REMOTE_ADDR="127.0.0.1")
        r2 = anon.post("/api/delivery/webhooks/cdek/order-status/", webhook_payload, format="json",
                       REMOTE_ADDR="127.0.0.1")
        self.assertEqual(r1.status_code, status.HTTP_200_OK)
        self.assertEqual(r2.status_code, status.HTTP_200_OK)
        self.assertEqual(CdekDeliveryStatusHistory.objects.filter(cdek_delivery=cdek_del).count(), 1)

        ret_resp = self.client.post("/api/return-requests/", {"order_delivery": od.id, "reason": "Не подошёл размер"},
                                    format="json")
        self.assertEqual(ret_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ReturnRequest.objects.count(), 1)

    @patch("delivery.kafka.producers.KafkaProducer.send")
    @patch("delivery.adapters.cdek.CDEKAdapter.cancel_delivery")
    def test_08_cancel_delivery_success(self, mock_cancel, mock_kafka):
        """Сценарий 15: запрос на отмену отправления в СДЭК -> 202 Accepted."""
        order = Order.objects.create(owner=self.buyer)
        od = OrderDelivery.objects.create(order=order, shop=self.shop1, delivery_type=1)
        CdekDelivery.objects.create(
            order_delivery=od,
            tariff_code=139,
            delivery_mode=1,
            location_from="Самара",
            location_from_region="Самарская область",
            location_to="Самара",
            location_to_region="Самарская область",
            cdek_uuid="44444444-4444-4444-4444-444444444444",
        )
        mock_cancel.return_value = CdekDeleteOrderResponseSchema(
            entity=CdekOrderEntitySchema(uuid="44444444-4444-4444-4444-444444444444"),
            requests=[CdekOrderRequestSchema(type="DELETE", state="ACCEPTED", date_time=datetime.now(dt_timezone.utc))],
        )
        del_resp = self.client.post("/api/delivery/cdek/delete/", {"cdek_uuid": "44444444-4444-4444-4444-444444444444"},
                                    format="json")
        self.assertEqual(del_resp.status_code, status.HTTP_202_ACCEPTED)

    def test_09_cached_tariffs_performance_p95_under_100ms(self):
        """Проверка нефункционального требования: отклик кэшированных справочников < 100 мс."""
        url = reverse("cdek-tariffs-list")
        self.client.get(url)

        durations_ms = []
        for _ in range(30):
            start = time.perf_counter()
            response = self.client.get(url)
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            durations_ms.append(elapsed_ms)

        durations_ms.sort()
        p95_ms = durations_ms[int(len(durations_ms) * 0.95) - 1]
        print(f"\n[PERF] p95 response time for {url}: {p95_ms:.2f} ms")
        self.assertLess(p95_ms, 100.0)


