import 'package:flutter/material.dart';
import 'package:share_plus/share_plus.dart';

class ProductDetailScreen extends StatefulWidget {
  final Map<String, dynamic> product;
  final List> siblingVariants;
  final Map<String, int> cartQuantities; // productId -> qty in cart
  final double currentCartTotal;
  final double freeDeliveryThreshold;
  final void Function(Map<String, dynamic> item, int newQty) onUpdateCart;
  final VoidCallback onOpenBasket;
  final VoidCallback onOpenSearch;
  final void Function(String brandName)? onBrandTap;

  const ProductDetailScreen({
    super.key,
    required this.product,
    this.siblingVariants = const [],
    required this.cartQuantities,
    required this.currentCartTotal,
    this.freeDeliveryThreshold = 199.0,
    required this.onUpdateCart,
    required this.onOpenBasket,
    required this.onOpenSearch,
    this.onBrandTap,
  });

  @override
  State<ProductDetailScreen> createState() => _ProductDetailScreenState();
}

class _ProductDetailScreenState extends State<ProductDetailScreen> {
  late Map<String, dynamic> _activeProduct;
  int _selectedPackIndex = 0;
  int _currentImageIndex = 0;
  bool _isWishlisted = false;
  bool _isDetailsExpanded = true;
  final PageController _pageController = PageController();

  @override
  void initState() {
    super.initState();
    _activeProduct = widget.product;
  }

  @override
  void dispose() {
    _pageController.dispose();
    super.dispose();
  }

  double _toDouble(dynamic value, [double fallback = 0.0]) {
    if (value is num) return value.toDouble();
    if (value is String) return double.tryParse(value) ?? fallback;
    return fallback;
  }

  int _toInt(dynamic value, [int fallback = 0]) {
    if (value is int) return value;
    if (value is num) return value.toInt();
    if (value is String) return int.tryParse(value) ?? fallback;
    return fallback;
  }

  List> get _packSizes {
    final raw = _activeProduct['pack_variants'];
    if (raw is List && raw.isNotEmpty) {
      return raw
          .whereType()
          .map((e) => Map<String, dynamic>.from(e))
          .toList();
    }
    // Fallback single pack from main product fields
    return [
      {
        'id': _activeProduct['id'],
        'label':
            (_activeProduct['unit'] ?? _activeProduct['pack_size'] ?? '1 Unit')
                .toString(),
        'price': _toDouble(
            _activeProduct['selling_price'] ?? _activeProduct['price'], 0),
        'mrp': _toDouble(
            _activeProduct['mrp'] ??
                _activeProduct['selling_price'] ??
                _activeProduct['price'],
            0),
        'unit_rate': (_activeProduct['unit_rate'] ?? '').toString(),
        'stock': _toInt(_activeProduct['stock'], 0),
      }
    ];
  }

  Map<String, dynamic> get _selectedPack {
    if (_selectedPackIndex >= _packSizes.length) _selectedPackIndex = 0;
    return _packSizes[_selectedPackIndex];
  }

  List<String> get _images {
    final imgs = _activeProduct['images'];
    if (imgs is List && imgs.isNotEmpty) {
      return imgs
          .map((e) => e.toString())
          .where((e) => e.isNotEmpty)
          .toList();
    }
    final single = (_activeProduct['image_url'] ?? '').toString();
    return single.isNotEmpty ? [single] : [];
  }

  int get _totalBasketItems =>
      widget.cartQuantities.values.fold(0, (sum, qty) => sum + qty);

  int _discountPercent(double price, double mrp) {
    if (mrp <= price || mrp <= 0) return 0;
    return (((mrp - price) / mrp) * 100).round();
  }

  @override
  Widget build(BuildContext context) {
    final pack = _selectedPack;
    final String activeId = (pack['id'] ?? _activeProduct['id'] ?? '').toString();
    final double price = _toDouble(pack['price'], 0);
    final double mrp = _toDouble(pack['mrp'], price);
    final int discount = _discountPercent(price, mrp);
    final int availableStock =
        _toInt(pack['stock'] ?? _activeProduct['stock'], 0);
    final int inCartQty = widget.cartQuantities[activeId] ?? 0;

    final String name = (_activeProduct['name'] ?? 'Product').toString();
    final String brand = (_activeProduct['brand'] ?? 'Swaraj Fresh').toString();
    final String description = (_activeProduct['description'] ?? '').toString();
    final bool isVeg = _activeProduct['is_veg'] != false;
    final double rating = _toDouble(_activeProduct['rating'], 0);
    final int ratingCount = _toInt(_activeProduct['rating_count'], 0);
    final bool boughtBefore = _activeProduct['bought_before'] == true;

    final double remainingForFreeDelivery =
        (widget.freeDeliveryThreshold - widget.currentCartTotal)
            .clamp(0.0, double.infinity);

    return Scaffold(
      backgroundColor: const Color(0xFFF6F7F9),
      body: SafeArea(
        child: Column(
          children: [
            Expanded(
              child: SingleChildScrollView(
                padding: const EdgeInsets.only(bottom: 24),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    // 1. TOP IMAGE CAROUSEL + FLOATING CONTROLS
                    _buildImageHeader(
                        name, brand, price, isVeg, rating, ratingCount),

                    // 2. MAIN PRODUCT INFO CARD
                    Container(
                      width: double.infinity,
                      color: Colors.white,
                      padding: const EdgeInsets.fromLTRB(16, 12, 16, 16),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          // Brand Pill + Bought Before badge
                          Wrap(
                            spacing: 8,
                            runSpacing: 6,
                            children: [
                              InkWell(
                                onTap: () => widget.onBrandTap?.call(brand),
                                borderRadius: BorderRadius.circular(6),
                                child: Container(
                                  padding: const EdgeInsets.symmetric(
                                      horizontal: 10, vertical: 4),
                                  decoration: BoxDecoration(
                                    color: const Color(0xFFE8F5E9),
                                    borderRadius: BorderRadius.circular(6),
                                  ),
                                  child: Row(
                                    mainAxisSize: MainAxisSize.min,
                                    children: [
                                      Text(
                                        brand,
                                        style: const TextStyle(
                                          color: Color(0xFF1B5E20),
                                          fontWeight: FontWeight.w700,
                                          fontSize: 12,
                                        ),
                                      ),
                                      const SizedBox(width: 2),
                                      const Icon(Icons.chevron_right,
                                          size: 16, color: Color(0xFF1B5E20)),
                                    ],
                                  ),
                                ),
                              ),
                              if (boughtBefore)
                                Container(
                                  padding: const EdgeInsets.symmetric(
                                      horizontal: 10, vertical: 4),
                                  decoration: BoxDecoration(
                                    color: const Color(0xFFF1F3F5),
                                    borderRadius: BorderRadius.circular(6),
                                  ),
                                  child: const Text(
                                    'Bought before',
                                    style: TextStyle(
                                      color: Color(0xFF495057),
                                      fontWeight: FontWeight.w600,
                                      fontSize: 12,
                                    ),
                                  ),
                                ),
                            ],
                          ),
                          const SizedBox(height: 10),

                          // Title + Wishlist Heart
                          Row(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Expanded(
                                child: Text(
                                  name,
                                  style: const TextStyle(
                                    fontSize: 20,
                                    fontWeight: FontWeight.w800,
                                    color: Color(0xFF1A1A1A),
                                    height: 1.25,
                                  ),
                                ),
                              ),
                              IconButton(
                                onPressed: () =>
                                    setState(() => _isWishlisted = !_isWishlisted),
                                icon: Icon(
                                  _isWishlisted
                                      ? Icons.favorite
                                      : Icons.favorite_border,
                                  color: _isWishlisted
                                      ? Colors.red
                                      : Colors.grey.shade600,
                                ),
                              ),
                            ],
                          ),
                          const SizedBox(height: 6),

                          // Price + MRP + % OFF
                          Row(
                            crossAxisAlignment: CrossAxisAlignment.center,
                            children: [
                              Container(
                                padding: const EdgeInsets.symmetric(
                                    horizontal: 6, vertical: 2),
                                decoration: BoxDecoration(
                                  color: discount > 0
                                      ? const Color(0xFFD8F3DC)
                                      : Colors.transparent,
                                  borderRadius: BorderRadius.circular(4),
                                ),
                                child: Text(
                                  '₹${price.toStringAsFixed(price % 1 == 0 ? 0 : 2)}',
                                  style: TextStyle(
                                    fontSize: 20,
                                    fontWeight: FontWeight.w900,
                                    color: discount > 0
                                        ? const Color(0xFF1B4332)
                                        : const Color(0xFF1A1A1A),
                                  ),
                                ),
                              ),
                              if (mrp > price) ...[
                                const SizedBox(width: 8),
                                Text(
                                  '₹${mrp.toStringAsFixed(mrp % 1 == 0 ? 0 : 2)}',
                                  style: const TextStyle(
                                    fontSize: 15,
                                    color: Colors.grey,
                                    decoration: TextDecoration.lineThrough,
                                  ),
                                ),
                              ],
                              if (discount > 0) ...[
                                const SizedBox(width: 8),
                                Text(
                                  '$discount% OFF',
                                  style: const TextStyle(
                                    fontSize: 13,
                                    fontWeight: FontWeight.w800,
                                    color: Color(0xFF2E7D32),
                                  ),
                                ),
                              ],
                            ],
                          ),

                          if (_packSizes.length == 1) ...[
                            const SizedBox(height: 6),
                            Text(
                              pack['label'].toString(),
                              style: TextStyle(
                                fontSize: 14,
                                fontWeight: FontWeight.w600,
                                color: Colors.grey.shade700,
                              ),
                            ),
                          ],
                        ],
                      ),
                    ),

                    // 3. PACK SIZES SELECTOR
                    if (_packSizes.length > 1) ...[
                      const SizedBox(height: 8),
                      _buildPackSizeSection(pack),
                    ],

                    // 4. VISUAL VARIANTS THUMBNAIL STRIP
                    if (widget.siblingVariants.length > 1) ...[
                      const SizedBox(height: 8),
                      _buildVariantsSection(),
                    ],

                    // 5. EXPANDABLE PRODUCT DETAILS ACCORDION
                    if (description.isNotEmpty) ...[
                      const SizedBox(height: 12),
                      const Padding(
                        padding: EdgeInsets.symmetric(horizontal: 16),
                        child: Text(
                          'Product details',
                          style: TextStyle(
                            fontSize: 17,
                            fontWeight: FontWeight.w800,
                            color: Color(0xFF1A1A1A),
                          ),
                        ),
                      ),
                      const SizedBox(height: 8),
                      Container(
                        margin: const EdgeInsets.symmetric(horizontal: 14),
                        decoration: BoxDecoration(
                          color: Colors.white,
                          borderRadius: BorderRadius.circular(12),
                          border: Border.all(color: Colors.grey.shade200),
                        ),
                        child: Column(
                          children: [
                            InkWell(
                              onTap: () => setState(
                                  () => _isDetailsExpanded = !_isDetailsExpanded),
                              borderRadius: BorderRadius.circular(12),
                              child: Padding(
                                padding: const EdgeInsets.all(14),
                                child: Row(
                                  mainAxisAlignment:
                                      MainAxisAlignment.spaceBetween,
                                  children: [
                                    const Text(
                                      'About the Product',
                                      style: TextStyle(
                                        fontSize: 15,
                                        fontWeight: FontWeight.w700,
                                      ),
                                    ),
                                    Icon(_isDetailsExpanded
                                        ? Icons.keyboard_arrow_up
                                        : Icons.keyboard_arrow_down),
                                  ],
                                ),
                              ),
                            ),
                            if (_isDetailsExpanded)
                              Padding(
                                padding:
                                    const EdgeInsets.fromLTRB(14, 0, 14, 14),
                                child: Text(
                                  description,
                                  style: TextStyle(
                                    fontSize: 14,
                                    height: 1.45,
                                    color: Colors.grey.shade700,
                                  ),
                                ),
                              ),
                          ],
                        ),
                      ),
                    ],
                  ],
                ),
              ),
            ),

            // 6. STICKY FREE DELIVERY BANNER + BASKET / ADD TO BASKET BAR
            _buildBottomStickyBar(
              activeId: activeId,
              pack: pack,
              inCartQty: inCartQty,
              availableStock: availableStock,
              remainingForFreeDelivery: remainingForFreeDelivery,
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildImageHeader(
    String name,
    String brand,
    double price,
    bool isVeg,
    double rating,
    int ratingCount,
  ) {
    final images = _images;
    return Container(
      height: 310,
      width: double.infinity,
      color: Colors.white,
      child: Stack(
        children: [
          if (images.isNotEmpty)
            PageView.builder(
              controller: _pageController,
              itemCount: images.length,
              onPageChanged: (idx) => setState(() => _currentImageIndex = idx),
              itemBuilder: (_, idx) => Padding(
                padding: const EdgeInsets.fromLTRB(28, 44, 28, 36),
                child: Image.network(
                  images[idx],
                  fit: BoxFit.contain,
                  errorBuilder: (_, __, ___) => const Icon(
                    Icons.shopping_bag_outlined,
                    size: 90,
                    color: Colors.grey,
                  ),
                ),
              ),
            )
          else
            const Center(
              child: Icon(Icons.inventory_2_outlined,
                  size: 96, color: Colors.grey),
            ),
          Positioned(
            top: 12,
            left: 12,
            child: _circleIconBtn(
              icon: Icons.arrow_back,
              onTap: () => Navigator.of(context).pop(),
            ),
          ),
          Positioned(
            top: 12,
            right: 12,
            child: Row(
              children: [
                _circleIconBtn(
                  icon: Icons.search,
                  onTap: widget.onOpenSearch,
                ),
                const SizedBox(width: 8),
                _circleIconBtn(
                  icon: Icons.reply_outlined,
                  flipHorizontal: true,
                  onTap: () async {
                    await SharePlus.instance.share(
                      ShareParams(
                        text:
                            'Check out $name ($brand) at ₹${price.toStringAsFixed(0)} on Swaraj Grocery Katol!',
                      ),
                    );
                  },
                ),
              ],
            ),
          ),
          Positioned(
            bottom: 12,
            left: 14,
            child: Container(
              width: 22,
              height: 22,
              decoration: BoxDecoration(
                color: Colors.white,
                border: Border.all(
                  color:
                      isVeg ? const Color(0xFF2E7D32) : const Color(0xFFC62828),
                  width: 1.8,
                ),
                borderRadius: BorderRadius.circular(4),
              ),
              child: Center(
                child: Container(
                  width: 10,
                  height: 10,
                  decoration: BoxDecoration(
                    color:
                        isVeg ? const Color(0xFF2E7D32) : const Color(0xFFC62828),
                    shape: BoxShape.circle,
                  ),
                ),
              ),
            ),
          ),
          if (images.length > 1)
            Positioned(
              bottom: 12,
              left: 0,
              right: 0,
              child: Center(
                child: Container(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                  decoration: BoxDecoration(
                    color: Colors.grey.shade200,
                    borderRadius: BorderRadius.circular(12),
                  ),
                  child: Row(
                    mainAxisSize: MainAxisSize.min,
                    children: List.generate(
                      images.length,
                      (i) => Container(
                        width: 6,
                        height: 6,
                        margin: const EdgeInsets.symmetric(horizontal: 2.5),
                        decoration: BoxDecoration(
                          shape: BoxShape.circle,
                          color: _currentImageIndex == i
                              ? Colors.grey.shade800
                              : Colors.grey.shade400,
                        ),
                      ),
                    ),
                  ),
                ),
              ),
            ),
          if (rating > 0)
            Positioned(
              bottom: 10,
              right: 14,
              child: Container(
                padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                decoration: BoxDecoration(
                  color: const Color(0xFFFFF8E1),
                  borderRadius: BorderRadius.circular(12),
                  border: Border.all(color: const Color(0xFFFFE082)),
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    const Icon(Icons.star, size: 14, color: Color(0xFFFF8F00)),
                    const SizedBox(width: 3),
                    Text(
                      ratingCount > 0 ? '$rating | $ratingCount' : '$rating',
                      style: const TextStyle(
                        fontSize: 12,
                        fontWeight: FontWeight.w700,
                        color: Color(0xFF4E342E),
                      ),
                    ),
                  ],
                ),
              ),
            ),
        ],
      ),
    );
  }

  Widget _buildPackSizeSection(Map<String, dynamic> selectedPack) {
    return Container(
      width: double.infinity,
      color: Colors.white,
      padding: const EdgeInsets.symmetric(vertical: 14),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 16),
            child: Text(
              'Pack sizes - ${selectedPack['label']}',
              style: const TextStyle(
                fontSize: 15,
                fontWeight: FontWeight.w800,
                color: Color(0xFF1A1A1A),
              ),
            ),
          ),
          const SizedBox(height: 10),
          SizedBox(
            height: 78,
            child: ListView.separated(
              padding: const EdgeInsets.symmetric(horizontal: 16),
              scrollDirection: Axis.horizontal,
              itemCount: _packSizes.length,
              separatorBuilder: (_, __) => const SizedBox(width: 10),
              itemBuilder: (_, idx) {
                final item = _packSizes[idx];
                final bool isSelected = idx == _selectedPackIndex;
                final double p = _toDouble(item['price'], 0);
                final double m = _toDouble(item['mrp'], p);
                final int off = _discountPercent(p, m);
                final String unitRate = (item['unit_rate'] ?? '').toString();

                return InkWell(
                  onTap: () => setState(() => _selectedPackIndex = idx),
                  borderRadius: BorderRadius.circular(10),
                  child: Container(
                    padding: const EdgeInsets.symmetric(
                        horizontal: 12, vertical: 10),
                    decoration: BoxDecoration(
                      color:
                          isSelected ? const Color(0xFFF3FBF4) : Colors.white,
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                        color: isSelected
                            ? const Color(0xFF1B5E20)
                            : Colors.grey.shade300,
                        width: isSelected ? 1.8 : 1,
                      ),
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      mainAxisAlignment: MainAxisAlignment.center,
                      children: [
                        Row(
                          children: [
                            Text(
                              item['label'].toString(),
                              style: const TextStyle(
                                fontSize: 14,
                                fontWeight: FontWeight.w700,
                              ),
                            ),
                            if (off > 0) ...[
                              const SizedBox(width: 8),
                              Text(
                                '$off% OFF',
                                style: const TextStyle(
                                  fontSize: 12,
                                  fontWeight: FontWeight.w800,
                                  color: Color(0xFF2E7D32),
                                ),
                              ),
                            ],
                          ],
                        ),
                        const SizedBox(height: 6),
                        Row(
                          children: [
                            Text(
                              '₹${p.toStringAsFixed(0)}',
                              style: const TextStyle(
                                fontSize: 14,
                                fontWeight: FontWeight.w800,
                              ),
                            ),
                            if (m > p) ...[
                              const SizedBox(width: 5),
                              Text(
                                '₹${m.toStringAsFixed(0)}',
                                style: const TextStyle(
                                  fontSize: 12,
                                  color: Colors.grey,
                                  decoration: TextDecoration.lineThrough,
                                ),
                              ),
                            ],
                            if (unitRate.isNotEmpty) ...[
                              const SizedBox(width: 6),
                              Text(
                                '($unitRate)',
                                style: TextStyle(
                                  fontSize: 11,
                                  color: Colors.grey.shade600,
                                ),
                              ),
                            ],
                          ],
                        ),
                      ],
                    ),
                  ),
                );
              },
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildVariantsSection() {
    return Container(
      width: double.infinity,
      color: Colors.white,
      padding: const EdgeInsets.symmetric(vertical: 14),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Padding(
            padding: EdgeInsets.symmetric(horizontal: 16),
            child: Text(
              'Variants:',
              style: TextStyle(fontSize: 15, fontWeight: FontWeight.w800),
            ),
          ),
          const SizedBox(height: 10),
          SizedBox(
            height: 76,
            child: ListView.separated(
              padding: const EdgeInsets.symmetric(horizontal: 16),
              scrollDirection: Axis.horizontal,
              itemCount: widget.siblingVariants.length,
              separatorBuilder: (_, __) => const SizedBox(width: 10),
              itemBuilder: (_, idx) {
                final variant = widget.siblingVariants[idx];
                final bool isCurrent = variant['id'] == _activeProduct['id'];
                final String thumb = (variant['image_url'] ?? '').toString();

                return InkWell(
                  onTap: () {
                    setState(() {
                      _activeProduct = variant;
                      _selectedPackIndex = 0;
                      _currentImageIndex = 0;
                    });
                  },
                  borderRadius: BorderRadius.circular(10),
                  child: Container(
                    width: 68,
                    padding: const EdgeInsets.all(6),
                    decoration: BoxDecoration(
                      color: Colors.white,
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                        color: isCurrent
                            ? const Color(0xFF1B5E20)
                            : Colors.grey.shade300,
                        width: isCurrent ? 2 : 1,
                      ),
                    ),
                    child: thumb.isNotEmpty
                        ? Image.network(thumb, fit: BoxFit.contain)
                        : Center(
                            child: Text(
                              (variant['variant_label'] ?? variant['name'] ?? '')
                                  .toString(),
                              maxLines: 2,
                              overflow: TextOverflow.ellipsis,
                              textAlign: TextAlign.center,
                              style: const TextStyle(fontSize: 10),
                            ),
                          ),
                  ),
                );
              },
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildBottomStickyBar({
    required String activeId,
    required Map<String, dynamic> pack,
    required int inCartQty,
    required int availableStock,
    required double remainingForFreeDelivery,
  }) {
    final bool outOfStock = availableStock <= 0;
    final bool canIncrement = inCartQty < availableStock;

    return Container(
      decoration: BoxDecoration(
        color: Colors.white,
        boxShadow: [
          BoxShadow(
            color: Colors.black.withValues(alpha: 0.06),
            blurRadius: 10,
            offset: const Offset(0, -3),
          ),
        ],
      ),
      padding: const EdgeInsets.fromLTRB(14, 8, 14, 12),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          Container(
            width: double.infinity,
            margin: const EdgeInsets.only(bottom: 10),
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
            decoration: BoxDecoration(
              color: const Color(0xFFE8F5E9),
              borderRadius: BorderRadius.circular(24),
              border: Border.all(color: const Color(0xFFC8E6C9)),
            ),
            child: Row(
              children: [
                Container(
                  padding: const EdgeInsets.all(6),
                  decoration: const BoxDecoration(
                    color: Colors.white,
                    shape: BoxShape.circle,
                  ),
                  child: const Icon(
                    Icons.delivery_dining,
                    color: Color(0xFF2E7D32),
                    size: 20,
                  ),
                ),
                const SizedBox(width: 10),
                Expanded(
                  child: remainingForFreeDelivery > 0
                      ? Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            const Text(
                              'Unlock FREE Delivery',
                              style: TextStyle(
                                fontWeight: FontWeight.w800,
                                fontSize: 13,
                                color: Color(0xFF1B5E20),
                              ),
                            ),
                            Text(
                              'Shop for ₹${remainingForFreeDelivery.toStringAsFixed(0)} more',
                              style: const TextStyle(
                                fontSize: 12,
                                color: Color(0xFF2E7D32),
                              ),
                            ),
                          ],
                        )
                      : const Text(
                          'FREE Delivery Unlocked!',
                          style: TextStyle(
                            fontWeight: FontWeight.w800,
                            fontSize: 13,
                            color: Color(0xFF1B5E20),
                          ),
                        ),
                ),
              ],
            ),
          ),
          Row(
            children: [
              Expanded(
                child: OutlinedButton(
                  onPressed: widget.onOpenBasket,
                  style: OutlinedButton.styleFrom(
                    backgroundColor: const Color(0xFFF1F8F2),
                    side: BorderSide(color: Colors.green.shade200),
                    padding: const EdgeInsets.symmetric(vertical: 14),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(12),
                    ),
                  ),
                  child: Row(
                    mainAxisAlignment: MainAxisAlignment.center,
                    children: [
                      const Icon(Icons.shopping_bag_outlined,
                          color: Color(0xFF1B5E20), size: 20),
                      const SizedBox(width: 8),
                      const Text(
                        'Basket',
                        style: TextStyle(
                          color: Color(0xFF1B5E20),
                          fontWeight: FontWeight.w800,
                          fontSize: 15,
                        ),
                      ),
                      if (_totalBasketItems > 0) ...[
                        const SizedBox(width: 6),
                        Container(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 7, vertical: 2),
                          decoration: const BoxDecoration(
                            color: Color(0xFF1B5E20),
                            shape: BoxShape.circle,
                          ),
                          child: Text(
                            '$_totalBasketItems',
                            style: const TextStyle(
                              color: Colors.white,
                              fontSize: 11,
                              fontWeight: FontWeight.w800,
                            ),
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: outOfStock
                    ? ElevatedButton(
                        onPressed: null,
                        style: ElevatedButton.styleFrom(
                          padding: const EdgeInsets.symmetric(vertical: 14),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(12),
                          ),
                        ),
                        child: const Text('Out of Stock'),
                      )
                    : inCartQty == 0
                        ? ElevatedButton(
                            onPressed: () {
                              widget.onUpdateCart(
                                {
                                  ..._activeProduct,
                                  'id': activeId,
                                  'pack_size': pack['label'],
                                  'selling_price': pack['price'],
                                  'mrp': pack['mrp'],
                                  'stock': availableStock,
                                },
                                1,
                              );
                            },
                            style: ElevatedButton.styleFrom(
                              backgroundColor: const Color(0xFF1B6E2D),
                              foregroundColor: Colors.white,
                              padding: const EdgeInsets.symmetric(vertical: 14),
                              shape: RoundedRectangleBorder(
                                borderRadius: BorderRadius.circular(12),
                              ),
                            ),
                            child: const Text(
                              'Add to Basket',
                              style: TextStyle(
                                fontWeight: FontWeight.w800,
                                fontSize: 15,
                              ),
                            ),
                          )
                        : Container(
                            padding: const EdgeInsets.symmetric(vertical: 6),
                            decoration: BoxDecoration(
                              color: const Color(0xFF1B6E2D),
                              borderRadius: BorderRadius.circular(12),
                            ),
                            child: Row(
                              mainAxisAlignment: MainAxisAlignment.spaceEvenly,
                              children: [
                                IconButton(
                                  onPressed: () => widget.onUpdateCart(
                                    {..._activeProduct, 'id': activeId},
                                    inCartQty - 1,
                                  ),
                                  icon: const Icon(Icons.remove,
                                      color: Colors.white),
                                ),
                                Text(
                                  '$inCartQty',
                                  style: const TextStyle(
                                    color: Colors.white,
                                    fontSize: 16,
                                    fontWeight: FontWeight.w800,
                                  ),
                                ),
                                IconButton(
                                  onPressed: canIncrement
                                      ? () => widget.onUpdateCart(
                                            {..._activeProduct, 'id': activeId},
                                            inCartQty + 1,
                                          )
                                      : null,
                                  icon: Icon(
                                    Icons.add,
                                    color: canIncrement
                                        ? Colors.white
                                        : Colors.white38,
                                  ),
                                ),
                              ],
                            ),
                          ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _circleIconBtn({
    required IconData icon,
    required VoidCallback onTap,
    bool flipHorizontal = false,
  }) {
    return Material(
      color: const Color(0xFFF1F3F5),
      shape: const CircleBorder(),
      child: InkWell(
        onTap: onTap,
        customBorder: const CircleBorder(),
        child: Padding(
          padding: const EdgeInsets.all(10),
          child: Transform.scale(
            scaleX: flipHorizontal ? -1 : 1,
            child: Icon(icon, size: 20, color: const Color(0xFF212529)),
          ),
        ),
      ),
    );
  }
}